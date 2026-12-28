"""A BUILD OUTLIVES THE API WORKER THAT STARTED IT (G18, behind BOSS_BUILD_HOST=detached).

WHY. A governed build (`code.task`) ran inside one HTTP request into one uvicorn worker process:
the worker container's lease POSTs /v1/code-tasks/step and the whole pipeline (design, tests,
implement, review, PR) runs in that request. On 2026-12-27 uvicorn's supervisor killed the API's
worker processes five times in thirty minutes (the Docker VM's swap ran out, a stall of a few
seconds froze the ping thread), and every build hosted by a killed worker died with it: "Server
disconnected without sending a response". #629 made such a kill retryable, but the build in
flight was still lost and its agents orphaned.

WHAT. With BOSS_BUILD_HOST=detached the request no longer hosts the build. It starts a BUILD HOST
for the run, a process of its own in a session of its own (`python -m apps.api.build_host`), and
waits for its answer:

  * the build host runs the same `run_code_task` the request ran, so the run's claim
    (run_liveness.run_once, code_task_runs.executor_process), its fencing, checkpoints and
    resume are unchanged; it registers as an API process (api_processes) so the claim is live;
  * a SIGKILL of the uvicorn worker that started it does not reach it (another session; the
    container's init adopts it), so the build carries on;
  * the redelivered job's request (any API worker) finds the live build host by its pid file and
    WAITS for it instead of starting the build again; its answer is the run's;
  * the answer is a file written atomically (never a pipe: a pipe dies with the request).

WHAT IS LEFT. The build host still lives in the API container, so a restart or redeploy of the
container ends it (the run's checkpoints and resume then apply, as before). Moving it to a
supervised build-runner service, and doing the same for discovery.run, self_fix.build,
quick.fix and investigation.run, is the next step.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("boss.build_host")

ENV_MODE = "BOSS_BUILD_HOST"
ENV_DIR = "BOSS_BUILD_HOST_DIR"
DETACHED = "detached"
DEFAULT_DIR = "/var/lib/boss/build-hosts"
POLL_SECONDS = 2.0


class BuildHostCrashed(RuntimeError):
    """The build host crashed: carries what it recorded on the run (stuck_work)."""


def detached() -> bool:
    """Does this install run builds in a detached build host (BOSS_BUILD_HOST=detached)?"""
    return (os.environ.get(ENV_MODE) or "").strip().lower() == DETACHED


def state_dir() -> Path:
    """Where build hosts keep their pid, answer and log files (BOSS_BUILD_HOST_DIR)."""
    raw = (os.environ.get(ENV_DIR) or "").strip()
    candidates = [Path(raw)] if raw else [Path(DEFAULT_DIR),
                                          Path(tempfile.gettempdir()) / "boss-build-hosts"]
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            if os.access(path, os.W_OK):
                return path
        except OSError:
            continue
    raise RuntimeError(f"no writable directory for build hosts ({', '.join(map(str, candidates))})")


def _safe(run_id: str) -> str:
    cleaned = "".join(ch for ch in str(run_id) if ch.isalnum() or ch in "_-")
    if not cleaned:
        raise ValueError("a build host needs a run id")
    return cleaned


def paths(run_id: str) -> dict[str, Path]:
    base = state_dir()
    name = _safe(run_id)
    return {"pid": base / f"{name}.pid", "result": base / f"{name}.result.json",
            "log": base / f"{name}.log"}


def _start_of(pid: int) -> Optional[str]:
    from .api_processes import process_start

    return process_start(pid)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # A zombie (exited, not yet reaped) is not a live build host.
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read().decode("utf-8", "replace")
        return raw[raw.rfind(")") + 2:].split()[0] != "Z"
    except (OSError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(int(pid))], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return bool(out) and not out.startswith("Z")
    except Exception:  # noqa: BLE001 — no ps: the signal said it exists
        return True


def host_alive(run_id: str) -> Optional[int]:
    """The pid of the live build host of `run_id`, or None. A pid reused by another process
    (another start time than the one recorded) is not it."""
    try:
        record = json.loads(paths(run_id)["pid"].read_text())
        pid = int(record["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not _pid_alive(pid):
        return None
    recorded = record.get("start")
    if recorded and _start_of(pid) not in (None, recorded):
        return None
    return pid


def _read_result(run_id: str) -> Optional[dict[str, Any]]:
    try:
        return json.loads(paths(run_id)["result"].read_text())
    except (OSError, ValueError):
        return None


def write_result(run_id: str, result: Any) -> None:
    """The build host's answer, written atomically (a reader never sees half of it)."""
    target = paths(run_id)["result"]
    tmp = target.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(result, default=str))
    os.replace(tmp, target)


def default_argv(run_id: str) -> list[str]:
    return [sys.executable, "-m", "apps.api.build_host", str(run_id)]


def spawn(run_id: str, *, job_id: Optional[str], fencing_token: Optional[str],
          argv: Optional[list[str]] = None) -> subprocess.Popen:
    """Start the build host of `run_id` in a session of its own. The lease token goes on its
    stdin (never argv or the environment, which other processes can read)."""
    files = paths(run_id)
    files["result"].unlink(missing_ok=True)
    logf = open(files["log"], "ab")  # noqa: SIM115 — handed to the child
    try:
        proc = subprocess.Popen(argv or default_argv(run_id), stdin=subprocess.PIPE,
                                stdout=logf, stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True)
    finally:
        logf.close()
    files["pid"].write_text(json.dumps({"pid": proc.pid, "start": _start_of(proc.pid),
                                        "run_id": str(run_id), "at": time.time()}))
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"job_id": job_id or "",
                                     "fencing_token": fencing_token or ""}).encode())
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        log.warning("build host of %s closed its stdin early", run_id)
    log.info("build_host_started run_id=%s pid=%s", run_id, proc.pid)
    return proc


def run_detached(run_id: str, *, job_id: Optional[str] = None,
                 fencing_token: Optional[str] = None, argv: Optional[list[str]] = None,
                 poll_seconds: float = POLL_SECONDS) -> dict[str, Any]:
    """Run the build of `run_id` in a build host and return its answer.

    A live build host of the run (one started by a request whose API worker has since died) is
    JOINED: this waits for it and returns its answer, and never starts a second one. A joined
    host that vanished without answering is replaced once by a fresh host (the run's own claim
    and resume decide what it repeats)."""
    proc: Optional[subprocess.Popen] = None
    replaced = False
    if host_alive(run_id) is None:
        proc = spawn(run_id, job_id=job_id, fencing_token=fencing_token, argv=argv)
    else:
        log.warning("build_host_joined run_id=%s — a build host is already running it; waiting "
                    "for its answer instead of starting the build again", run_id)
    while True:
        answer = _read_result(run_id)
        if answer is not None and (proc is None or proc.poll() is not None):
            break
        if proc is not None:
            if proc.poll() is not None:
                answer = _read_result(run_id)
                if answer is None:
                    raise BuildHostCrashed(
                        f"the build host of {run_id} exited ({proc.returncode}) without an "
                        f"answer; its log is {paths(run_id)['log']}")
                break
        elif host_alive(run_id) is None:
            answer = _read_result(run_id)
            if answer is not None:
                break
            if replaced:
                raise BuildHostCrashed(f"the build host of {run_id} ended without an answer")
            replaced = True
            proc = spawn(run_id, job_id=job_id, fencing_token=fencing_token, argv=argv)
        time.sleep(poll_seconds)
    if isinstance(answer, dict) and answer.get("crashed"):
        raise BuildHostCrashed(str(answer.get("said") or "the build host crashed"))
    return answer if isinstance(answer, dict) else {"result": answer}


def child_main(run_id: str, execute: Callable[[str, str], Any],
               on_crash: Optional[Callable[[BaseException], str]] = None,
               stdin: Any = None) -> int:
    """The build host's body: read the lease from stdin, run the build, write the answer."""
    raw = (stdin or sys.stdin).read()
    try:
        lease = json.loads(raw) if raw else {}
    except ValueError:
        lease = {}
    try:
        result = execute(str(lease.get("job_id") or ""), str(lease.get("fencing_token") or ""))
    except BaseException as exc:  # noqa: BLE001 — every ending is answered
        said = on_crash(exc) if on_crash is not None else f"{type(exc).__name__}: {exc}"
        write_result(run_id, {"crashed": True, "said": said})
        log.exception("build_host_crashed run_id=%s", run_id)
        return 1
    write_result(run_id, result)
    return 0
