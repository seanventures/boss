"""THE BUILD RUNNER: the service that hosts every long build, outside the api container.

`python -m apps.api.build_runner` (compose service `build-runner`: the api image, the same
sandbox entrypoint and NET_ADMIN fence, its own container). It owns no database row and no
port: it watches the directory it shares with the API (build_host.state_dir()) and, each tick:

  * beats `runner.json` ({boot, pid, at, draining, running}), which is how the API knows it is
    there (build_host.runner_alive);
  * ADMITS each request first (build_host.admit_request): a well-formed name, a known kind,
    identifiers only, and the API's signature. Anything else is refused, logged and removed:
    a writer of the shared directory cannot start any work;
  * starts a build host (`python -m apps.api.build_host`, a FIXED argv: the job and its lease go
    on its stdin; no shell, no request field on the command line) in a session of its own
    for every REQUEST that has no live host and no answer yet, including the requests a
    previous boot of the runner left unfinished: a killed runner RESUMES its builds on restart,
    from the run's checkpoints (run_code_task's claim and resume decide what is repeated);
  * beats `<name>.alive` for every live host, so the API waits instead of starting it again;
  * answers for a host that ended without answering (killed, out of memory) and ends whatever
    it left in its session, then removes the request.

A request started MAX_STARTS times without an answer is answered as a crash rather than started
forever. DRAINING (an upgrade: `build_runner drain`) starts no new host; the waiting requests
stay on disk and the next runner starts them. `status --idle` exits 0 when nothing runs, which
is what the upgrade waits for before it recreates this container on the new image.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional, Sequence

from . import build_host
from .log_safe import log_safe

log = logging.getLogger("boss.build_runner")

MAX_STARTS = 3


class Runner:
    def __init__(self, *, argv: Optional[Sequence[str]] = None,
                 tick: float = build_host.RUNNER_TICK_SECONDS):
        self.boot = uuid.uuid4().hex[:12]
        self.tick = tick
        # The build host's command line: fixed (tests pass a stand-in), never from a request.
        self.argv = list(build_host.HOST_ARGV if argv is None else argv)
        self.children: dict[str, subprocess.Popen] = {}
        self.stop = threading.Event()
        self.base = build_host.state_dir()
        (self.base / "requests").mkdir(parents=True, exist_ok=True)
        for path in (self.base, self.base / "requests"):
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass

    # ── state ──────────────────────────────────────────────────────────────────────────────

    def draining(self) -> bool:
        marker = build_host._read_json(self.base / "drain.json")
        return isinstance(marker, dict) and marker.get("boot") in (self.boot, "*")

    def beat(self) -> None:
        build_host._write_json(self.base / "runner.json", {
            "boot": self.boot, "pid": os.getpid(), "at": time.time(),
            "draining": self.draining(), "running": sorted(self.children),
            "source": os.environ.get("BOSS_SOURCE_SHA") or ""})

    def requests(self) -> list[Path]:
        try:
            return sorted((self.base / "requests").glob("*.json"))
        except OSError:
            return []

    # ── one tick ───────────────────────────────────────────────────────────────────────────

    def _end_session(self, proc: subprocess.Popen) -> None:
        """What an ended host left behind in its session (agents, servers) ends with it."""
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _finish(self, name: str) -> None:
        build_host.paths(name)["request"].unlink(missing_ok=True)
        build_host.paths(name)["alive"].unlink(missing_ok=True)

    def reap(self) -> None:
        for name, proc in list(self.children.items()):
            code = proc.poll()
            if code is None:
                continue
            del self.children[name]
            self._end_session(proc)
            if build_host._read_result(name) is None:
                build_host.write_result(name, {
                    "crashed": True,
                    "said": (f"the build host of {name} exited ({code}) without an answer "
                             f"(killed or out of memory?); its log is "
                             f"{build_host.paths(name)['log']}")})
            log.info("build_host_ended name=%s code=%s", log_safe(name), code)
            self._finish(name)

    def refuse(self, path: Path, refused: build_host.RequestRefused) -> None:
        """A request that failed admission: logged and removed, never started."""
        log.warning("build_request_refused file=%s — %s; it is removed, nothing is started",
                    log_safe(path.name), log_safe(refused.why))
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove the refused request %s", log_safe(path.name))

    def start(self, job: build_host.HostJob, request: dict[str, Any]) -> None:
        name = job.name
        starts = int(request.get("starts") or 0) + 1
        if starts > MAX_STARTS:
            build_host.write_result(name, {
                "crashed": True,
                "said": (f"{name} was started {MAX_STARTS} times by the build runner without "
                         "finishing; it is not started again")})
            self._finish(name)
            return
        request["starts"] = starts
        request["boot"] = self.boot
        build_host._write_json(build_host.paths(name)["request"], request)
        if starts > 1:
            log.warning("build_host_resumed name=%s start=%d — a previous runner ended before "
                        "it answered; it resumes from its checkpoint", log_safe(name), starts)
        proc = build_host.spawn(job, argv=self.argv, boot=self.boot)
        self.children[name] = proc

    def step(self) -> None:
        self.reap()
        draining = self.draining()
        for path in self.requests():
            if path.stem in self.children:
                name = path.stem
                build_host._write_json(build_host.paths(name)["alive"], {
                    "boot": self.boot, "at": time.time(), "pid": self.children[name].pid})
                continue
            try:
                job, request = build_host.admit_request(path)
            except build_host.RequestRefused as refused:
                self.refuse(path, refused)
                continue
            name = job.name
            files = build_host.paths(name)
            if files["result"].exists():
                self._finish(name)       # answered (by a host a previous runner started)
                continue
            if draining:
                continue
            try:
                self.start(job, request)
            except Exception:  # noqa: BLE001 — one bad request never stops the others
                log.exception("build_host_start_failed name=%s", log_safe(name))
                build_host.write_result(name, {"crashed": True,
                                               "said": f"the build runner could not start {name}"})
                self._finish(name)
                continue
            build_host._write_json(files["alive"], {"boot": self.boot, "at": time.time(),
                                                    "pid": self.children[name].pid})
        self.beat()

    def serve(self) -> None:
        log.info("build_runner_started boot=%s dir=%s", self.boot, self.base)
        while not self.stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001 — the loop is the service
                log.exception("build_runner_tick_failed")
            self.stop.wait(self.tick)


# ── the CLI's verbs ────────────────────────────────────────────────────────────────────────


def state() -> dict[str, Any]:
    beat = build_host.runner_state()
    pending = sorted(p.stem for p in (build_host.state_dir() / "requests").glob("*.json")
                     if build_host.valid_name(p.stem)) \
        if (build_host.state_dir() / "requests").exists() else []
    running = [n for n in pending if build_host.remote_alive(n)]
    return {"alive": build_host.runner_alive(), "boot": beat.get("boot"),
            "draining": bool(beat.get("draining")), "running": running,
            "waiting": [n for n in pending if n not in running]}


def drain(boot: Optional[str] = None) -> dict[str, Any]:
    """Start no new build in this runner (the upgrade swaps it once nothing runs)."""
    target = boot or build_host.runner_state().get("boot") or "*"
    build_host._write_json(build_host.state_dir() / "drain.json",
                           {"boot": target, "at": time.time()})
    return {"draining": target}


def undrain() -> None:
    (build_host.state_dir() / "drain.json").unlink(missing_ok=True)


def main(argv: Optional[list[str]] = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    verb = args[0] if args else "serve"
    if verb == "status":
        now = state()
        print(json.dumps(now))
        if "--idle" in args:
            return 0 if not now["running"] else 1
        return 0
    if verb == "drain":
        print(json.dumps(drain()))
        return 0
    if verb == "undrain":
        undrain()
        return 0
    if verb != "serve":
        print("usage: python -m apps.api.build_runner [serve | status [--idle] | drain | undrain]",
              file=sys.stderr)
        return 2
    logging.basicConfig(level=os.environ.get("BOSS_BUILD_RUNNER_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    runner = Runner()
    # A previous boot's drain marker is not this one's: a fresh runner takes work.
    marker = build_host._read_json(runner.base / "drain.json")
    if isinstance(marker, dict) and marker.get("boot") not in (runner.boot, "*"):
        undrain()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: runner.stop.set())
    runner.serve()
    # Stopping leaves the hosts to the container's end; their requests stay on disk and the
    # next runner resumes them.
    log.info("build_runner_stopped boot=%s running=%s", runner.boot, sorted(runner.children))
    return 0
