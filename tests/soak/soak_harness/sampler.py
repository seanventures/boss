"""One sample of the install, every interval (60 s by default), appended to the JSONL timeline.

A sample: per-container memory (docker stats, and the cgroup's anon RSS / swap / oom_kill
counters), the Docker VM's memory and swap, OOM events (container OOMKilled, cgroup oom_kill
deltas, the kernel log where readable), API worker restarts (the API's log since the last sample,
and worker pids that changed), GET /v1/system/resources (level + reasons), orphaned and zombie
processes in the API container, Postgres client connections, and disk.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Optional

from . import docker
from .api import Api, ApiDown


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Sampler:
    def __init__(self, api: Api, *, prefix: str = "boss-community", dmesg_every: int = 10):
        self.api = api
        self.prefix = prefix
        self.api_c = f"{prefix}-api-1"
        self.db_c = f"{prefix}-db-1"
        self.dmesg_every = dmesg_every
        self.n = 0
        self.since = now()
        self.workers_seen: set[int] = set()
        self.last_workers: list[int] = []
        self.base_cgroup_oom: dict[str, int] = {}
        self.base_restart: dict[str, int] = {}
        self.base_dmesg: Optional[int] = None

    def sample(self) -> dict[str, Any]:
        self.n += 1
        at = now()
        row: dict[str, Any] = {"kind": "sample", "at": at, "n": self.n}
        names = docker.containers(self.prefix)
        info = docker.inspect(names)
        st = docker.stats([n for n in names if (info.get(n) or {}).get("status") == "running"])
        per: dict[str, Any] = {}
        for name in names:
            i = info.get(name) or {}
            c: dict[str, Any] = {"status": i.get("status"), "health": i.get("health"),
                                 "oom_killed": i.get("oom_killed"),
                                 "restart_count": i.get("restart_count"),
                                 "started_at": i.get("started_at")}
            c.update(st.get(name) or {})
            if i.get("status") == "running":
                cg = docker.cgroup(name)
                if cg:
                    c.update(cg)
                    base = self.base_cgroup_oom.setdefault(name, cg.get("oom_kill", 0))
                    c["oom_kill_delta"] = max(0, cg.get("oom_kill", 0) - base)
            base_r = self.base_restart.setdefault(name, int(i.get("restart_count") or 0))
            c["restart_delta"] = max(0, int(i.get("restart_count") or 0) - base_r)
            per[name.removeprefix(self.prefix + "-")] = c
        row["containers"] = per
        row["vm"] = docker.meminfo(self.api_c)

        # OOM in the kernel log (a privileged read; often unavailable on Docker Desktop).
        if self.n == 1 or self.n % self.dmesg_every == 0:
            d = docker.dmesg_ooms(self.api_c)
            if d is not None:
                if self.base_dmesg is None:
                    self.base_dmesg = d
                row["dmesg_oom_delta"] = max(0, d - self.base_dmesg)

        # API worker restarts: log lines since the last sample, and pid churn.
        log = docker.logs_since(self.api_c, self.since)
        self.since = at
        row["worker_restart_lines"] = docker.count_worker_restarts(log) if log is not None else None
        procs = docker.processes(self.api_c)
        if procs is not None:
            census = docker.process_census(procs)
            workers = census.pop("api_workers")
            new = [p for p in workers if p not in self.workers_seen]
            if self.workers_seen and new:
                census["new_worker_pids"] = len(new)
            self.workers_seen.update(workers)
            census["api_worker_count"] = len(workers)
            row["procs"] = census
        row["pg"] = docker.pg_connections(self.db_c)
        row["disk"] = docker.disk(self.api_c, "/var/lib/boss") or docker.disk(self.api_c, "/")

        # BOSS's own reading.
        try:
            status, body = self.api.get("/v1/system/resources", timeout=20)
            if status == 200 and isinstance(body, dict):
                row["resources"] = {"level": body.get("level"), "reasons": body.get("reasons"),
                                    "machine": body.get("machine"),
                                    "sandbox_orphans": body.get("sandbox_orphans"),
                                    "api_workers": body.get("api_workers"),
                                    "db_sessions": body.get("db_sessions")}
            else:
                row["resources"] = {"unavailable": status}
        except ApiDown as exc:
            row["resources"] = {"unavailable": str(exc)}
        try:
            row["health_ok"] = self.api.healthy()
        except Exception:  # noqa: BLE001
            row["health_ok"] = False
        return row
