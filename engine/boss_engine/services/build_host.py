"""A BUILD OUTLIVES THE API THAT STARTED IT (G18; Phase 0b-A: the build runner).

WHY. A governed build (`code.task`) ran inside one HTTP request into one uvicorn worker process:
the worker container's lease POSTs /v1/code-tasks/step and the whole pipeline (design, tests,
implement, review, PR) runs in that request. On 2026-12-27 uvicorn's supervisor killed the API's
worker processes five times in thirty minutes, and every build hosted by a killed worker died
with it. #639 moved the build into a BUILD HOST of its own (`python -m apps.api.build_host`), but
that host still lived in the api container, so a restart, an upgrade or a redeploy of the
container still ended every build in flight.

THREE MODES (BOSS_BUILD_HOST):

  * ``runner`` (the compose default): the build host runs in the BUILD-RUNNER service
    (`python -m apps.api.build_runner`, the api image, its own container). The API and the
    runner share one directory (BOSS_BUILD_HOST_DIR, a named volume, boss-only 0700). The API
    writes a REQUEST there; the runner starts the build host, keeps it alive and says so; the
    build host writes its ANSWER there. Restarting, upgrading or redeploying the api container
    never touches the build. If the runner is not running at all, the build falls back to a
    build host in the api container (``detached``) and says so.
  * ``detached``: #639's build host in the api container (survives an API worker kill only).
  * empty / ``off``: inside the API request, as before.

THE API STAYS THE CONTROL PLANE. The worker still leases the job and still POSTs the same step
endpoint; the request only waits for the answer. The run's claim (run_liveness.run_once,
code_task_runs.executor_process), its fencing, checkpoints and resume are those of
`run_code_task`, unchanged: the build host registers as an API process (api_processes) from the
runner's container, so the claim is live there.

A REJOIN IS FREE. A request that finds the job already running JOINS it instead of starting it
again. When the joining request holds a NEWER lease than the build (a redelivery: the old attempt
was spent when the API went away), that attempt is given back (`on_rejoin`, JobLeaseService
.refund_rejoined_attempt) once per lease, and the request on disk takes the new lease, so a build
the runner has to restart runs under the job's live lease. The worker itself re-asks under the
SAME lease after an API restart (X-Boss-Rejoin: `rejoin`), which spends nothing at all.

Every long job kind uses this (KINDS): code.task, discovery.run, self_fix.build and
investigation.run. quick.fix's step is only its admission answer (the quick lane's reserved slot),
so nothing long runs in that request to move.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

log = logging.getLogger("boss.build_host")

ENV_MODE = "BOSS_BUILD_HOST"
ENV_DIR = "BOSS_BUILD_HOST_DIR"
#: Set in a build host's own environment: work that must outlive a short-lived host (the
#: auto-preview) is handed back to the API instead (in_child()).
ENV_CHILD = "BOSS_BUILD_HOST_CHILD"
DETACHED = "detached"
RUNNER = "runner"
OFF_VALUES = ("", "off", "inline", "request", "0", "false", "no")
DEFAULT_DIR = "/var/lib/boss/build-hosts"
POLL_SECONDS = 2.0

#: Long job kinds that run in a build host -> the field of their payload that names the job.
KINDS: dict[str, str] = {
    "code.task": "run_id",
    "discovery.run": "run_id",
    "self_fix.build": "self_fix_id",
    "investigation.run": "investigation_id",
}
_TAGS = {"code.task": "", "discovery.run": "discovery", "self_fix.build": "selffix",
         "investigation.run": "investigation"}

#: The runner rewrites its heartbeat (runner.json) and each live host's (<name>.alive) every
#: tick; older than stale_seconds() they no longer say "alive". A waiting request gives up only
#: on a runner silent for runner_gone_seconds(): a machine that slept is not a dead runner, and
#: the runner's own restart resumes the build.
RUNNER_TICK_SECONDS = 1.0


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def stale_seconds() -> float:
    return _float_env("BOSS_BUILD_RUNNER_STALE_SECONDS", 15.0)


def runner_gone_seconds() -> float:
    return _float_env("BOSS_BUILD_RUNNER_WAIT_SECONDS", 1800.0)


class BuildHostCrashed(RuntimeError):
    """The build host crashed: carries what it recorded on the run (stuck_work)."""


# ── mode ───────────────────────────────────────────────────────────────────────────────────


def mode() -> str:
    """``runner``, ``detached`` or ``""`` (in the request)."""
    raw = (os.environ.get(ENV_MODE) or "").strip().lower()
    if raw in OFF_VALUES:
        return ""
    if raw in (DETACHED, RUNNER):
        return raw
    log.warning("BOSS_BUILD_HOST=%r is not runner, detached or off; builds run in the request",
                raw)
    return ""


def detached() -> bool:
    """Does this install run long jobs in a build host (the runner's or the API's own)?"""
    return mode() != ""


def in_child() -> bool:
    """Is this process a build host (started by spawn)?"""
    return (os.environ.get(ENV_CHILD) or "") == "1"


# ── names and files ────────────────────────────────────────────────────────────────────────


def state_dir() -> Path:
    """Where build hosts keep their requests, pids, answers and logs (BOSS_BUILD_HOST_DIR). In
    compose it is a named volume both the api and the build-runner mount."""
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


def _safe(value: str) -> str:
    cleaned = "".join(ch for ch in str(value) if ch.isalnum() or ch in "_-")
    if not cleaned:
        raise ValueError("a build host needs an id")
    return cleaned


def name_for(kind: str, key: str) -> str:
    """The file name of one hosted job. A code task keeps #639's (its run id)."""
    if kind not in KINDS:
        raise ValueError(f"{kind} does not run in a build host")
    tag = _TAGS[kind]
    return f"{tag}__{_safe(key)}" if tag else _safe(key)


def parse_name(name: str) -> tuple[str, str]:
    tag, sep, key = name.partition("__")
    if not sep:
        return "code.task", name
    for kind, value in _TAGS.items():
        if value and value == tag:
            return kind, key
    raise ValueError(f"not a build host name: {name}")


def paths(name: str) -> dict[str, Path]:
    base = state_dir()
    name = _safe(name)
    return {"pid": base / f"{name}.pid", "result": base / f"{name}.result.json",
            "log": base / f"{name}.log", "request": base / "requests" / f"{name}.json",
            "alive": base / f"{name}.alive", "lock": base / f"{name}.lock"}


def token_hash(lease: Optional[dict[str, Any]]) -> str:
    token = str((lease or {}).get("fencing_token") or (lease or {}).get("lease_token") or "")
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""


def _write_json(path: Path, value: Any) -> None:
    """Atomically (a reader never sees half of it) and owner-only (a lease is in it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(value, default=str))
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _locked(name: str) -> Iterator[None]:
    """One submitter at a time per hosted job, across processes and containers (an flock on
    the shared volume: both containers run on the same kernel)."""
    import fcntl

    fd = os.open(paths(name)["lock"], os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ── liveness ───────────────────────────────────────────────────────────────────────────────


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


def host_alive(name: str) -> Optional[int]:
    """The pid of the live build host of `name` started IN THIS CONTAINER (detached), or None.
    A pid the runner recorded means nothing here; a pid reused by another process (another
    start time than the one recorded) is not it."""
    record = _read_json(paths(name)["pid"])
    if not isinstance(record, dict):
        return None
    try:
        pid = int(record["pid"])
    except (KeyError, TypeError, ValueError):
        return None
    if record.get("boot"):
        return None
    if not _pid_alive(pid):
        return None
    recorded = record.get("start")
    if recorded and _start_of(pid) not in (None, recorded):
        return None
    return pid


def _fresh(path: Path, max_age: float) -> bool:
    record = _read_json(path)
    try:
        return time.time() - float(record["at"]) <= max_age  # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return False


def runner_alive(max_age: Optional[float] = None) -> bool:
    """Is the build-runner service beating into the shared directory?"""
    return _fresh(state_dir() / "runner.json", stale_seconds() if max_age is None else max_age)


def runner_state() -> dict[str, Any]:
    state = _read_json(state_dir() / "runner.json")
    return state if isinstance(state, dict) else {}


def remote_alive(name: str) -> bool:
    """Does the runner say the build host of `name` is alive (its .alive beat is fresh)?"""
    return _fresh(paths(name)["alive"], stale_seconds())


def _read_result(name: str) -> Optional[Any]:
    return _read_json(paths(name)["result"])


def write_result(name: str, result: Any) -> None:
    """The build host's answer, written atomically."""
    _write_json(paths(name)["result"], result)


def status(kind: str, key: str) -> dict[str, Any]:
    """What is known of one hosted job: requested, alive (here or in the runner), answered."""
    name = name_for(kind, key)
    files = paths(name)
    return {"name": name, "requested": files["request"].exists(),
            "alive": bool(host_alive(name) or remote_alive(name)),
            "answered": files["result"].exists(), "mode": mode(),
            "runner_alive": runner_alive()}


# ── spawning (the API's own detached host, and the runner's) ───────────────────────────────


def default_argv(kind_or_run_id: str, key: Optional[str] = None) -> list[str]:
    if key is None:
        return [sys.executable, "-m", "apps.api.build_host", str(kind_or_run_id)]
    return [sys.executable, "-m", "apps.api.build_host", str(kind_or_run_id), str(key)]


def argv_for(name: str) -> list[str]:
    kind, key = parse_name(name)
    return default_argv(key) if kind == "code.task" else default_argv(kind, key)


def spawn(name: str, lease: Optional[dict[str, Any]] = None, *,
          argv: Optional[list[str]] = None, boot: Optional[str] = None,
          job_id: Optional[str] = None, fencing_token: Optional[str] = None,
          ) -> subprocess.Popen:
    """Start the build host of `name` in a session of its own. The lease goes on its stdin
    (never argv or the environment, which other processes can read)."""
    if lease is None:
        lease = {"job_id": job_id or "", "fencing_token": fencing_token or ""}
    files = paths(name)
    files["result"].unlink(missing_ok=True)
    env = dict(os.environ)
    env[ENV_CHILD] = "1"
    logf = open(files["log"], "ab")  # noqa: SIM115 — handed to the child
    try:
        proc = subprocess.Popen(argv or argv_for(name), stdin=subprocess.PIPE, stdout=logf,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True, env=env)
    finally:
        logf.close()
    _write_json(files["pid"], {"pid": proc.pid, "start": _start_of(proc.pid), "name": name,
                               "boot": boot, "token": token_hash(lease), "at": time.time()})
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(lease).encode())
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        log.warning("build host of %s closed its stdin early", name)
    log.info("build_host_started name=%s pid=%s", name, proc.pid)
    return proc


# ── the API side ───────────────────────────────────────────────────────────────────────────


def _crash_check(answer: Any) -> dict[str, Any]:
    if isinstance(answer, dict) and answer.get("crashed"):
        raise BuildHostCrashed(str(answer.get("said") or "the build host crashed"))
    return answer if isinstance(answer, dict) else {"result": answer}


def _note_rejoin(name: str, lease: dict[str, Any], held: str,
                 on_rejoin: Optional[Callable[[dict[str, Any]], Any]]) -> bool:
    """A request joined a live job under ANOTHER lease than the job's: give the attempt its
    redelivery took back. True when the lease was another one."""
    mine = token_hash(lease)
    if not mine or mine == held:
        return False
    log.warning("build_host_rejoined name=%s — joined under a newer lease; the attempt the "
                "redelivery took is given back", name)
    if on_rejoin is not None:
        try:
            on_rejoin(lease)
        except Exception:  # noqa: BLE001 — a refund never stops the join
            log.warning("could not give back the rejoined attempt of %s", name, exc_info=True)
    return True


def _wait_local(name: str, proc: Optional[subprocess.Popen], lease: dict[str, Any],
                argv: Optional[list[str]], poll_seconds: float) -> dict[str, Any]:
    replaced = False
    while True:
        answer = _read_result(name)
        if answer is not None and (proc is None or proc.poll() is not None):
            break
        if proc is not None:
            if proc.poll() is not None:
                answer = _read_result(name)
                if answer is None:
                    raise BuildHostCrashed(
                        f"the build host of {name} exited ({proc.returncode}) without an "
                        f"answer; its log is {paths(name)['log']}")
                break
        elif host_alive(name) is None:
            answer = _read_result(name)
            if answer is not None:
                break
            if replaced:
                raise BuildHostCrashed(f"the build host of {name} ended without an answer")
            replaced = True
            proc = spawn(name, lease, argv=argv)
        time.sleep(poll_seconds)
    return _crash_check(answer)


def run_detached(run_id: str, *, job_id: Optional[str] = None,
                 fencing_token: Optional[str] = None, argv: Optional[list[str]] = None,
                 poll_seconds: float = POLL_SECONDS, kind: str = "code.task",
                 lease: Optional[dict[str, Any]] = None,
                 on_rejoin: Optional[Callable[[dict[str, Any]], Any]] = None) -> dict[str, Any]:
    """Run one hosted job in a build host IN THIS CONTAINER and return its answer (#639).

    A live build host of the job (one started by a request whose API worker has since died) is
    JOINED: this waits for it and returns its answer, and never starts a second one. A joined
    host that vanished without answering is replaced once by a fresh host (the run's own claim
    and resume decide what it repeats)."""
    lease = dict(lease or {"job_id": job_id or "", "fencing_token": fencing_token or ""})
    name = name_for(kind, run_id)
    proc: Optional[subprocess.Popen] = None
    with _locked(name):
        if host_alive(name) is None:
            proc = spawn(name, lease, argv=argv)
        else:
            log.warning("build_host_joined name=%s — a build host is already running it; "
                        "waiting for its answer instead of starting the build again", name)
            record = _read_json(paths(name)["pid"]) or {}
            if _note_rejoin(name, lease, str(record.get("token") or ""), on_rejoin):
                _write_json(paths(name)["pid"], {**record, "token": token_hash(lease)})
    return _wait_local(name, proc, lease, argv, poll_seconds)


def _submit_to_runner(name: str, kind: str, key: str, lease: dict[str, Any],
                      on_rejoin: Optional[Callable[[dict[str, Any]], Any]],
                      *, only_join: bool) -> Optional[str]:
    """Under the job's lock: join what is there, else (unless only_join) write the request.
    Returns "joined", "submitted", or None (only_join and nothing to join)."""
    files = paths(name)
    with _locked(name):
        request = _read_json(files["request"])
        if isinstance(request, dict) or remote_alive(name) or (
                only_join and files["result"].exists()):
            if isinstance(request, dict) and _note_rejoin(
                    name, lease, str(request.get("token") or ""), on_rejoin):
                # A build the runner has to start again runs under the job's live lease.
                request.update({"lease": lease, "token": token_hash(lease),
                                "rejoined_at": time.time()})
                _write_json(files["request"], request)
            log.warning("build_host_joined name=%s — the build runner is already running it; "
                        "waiting for its answer instead of starting the build again", name)
            return "joined"
        if only_join:
            return None
        files["result"].unlink(missing_ok=True)
        _write_json(files["request"], {"kind": kind, "key": key, "name": name, "lease": lease,
                                       "token": token_hash(lease), "at": time.time(),
                                       "starts": 0})
        log.info("build_host_requested name=%s — the build runner starts it", name)
        return "submitted"


def _wait_runner(name: str, poll_seconds: float) -> dict[str, Any]:
    files = paths(name)
    silent_since: Optional[float] = None
    vanished_since: Optional[float] = None
    while True:
        answer = _read_result(name)
        if answer is not None:
            return _crash_check(answer)
        now = time.monotonic()
        if runner_alive():
            silent_since = None
            if not files["request"].exists() and not remote_alive(name):
                # The runner removes a request only after its answer is written.
                vanished_since = vanished_since or now
                if now - vanished_since > max(10.0, 5 * RUNNER_TICK_SECONDS):
                    raise BuildHostCrashed(f"the build runner dropped {name} without an answer")
            else:
                vanished_since = None
        else:
            silent_since = silent_since or now
            if now - silent_since > runner_gone_seconds():
                raise BuildHostCrashed(
                    f"the build runner has not answered for {int(now - silent_since)} s; "
                    f"{name} resumes from its checkpoint when the runner is back")
        time.sleep(poll_seconds)


def run_hosted(kind: str, key: str, lease: dict[str, Any], *,
               poll_seconds: float = POLL_SECONDS, argv: Optional[list[str]] = None,
               on_rejoin: Optional[Callable[[dict[str, Any]], Any]] = None) -> dict[str, Any]:
    """Run one long job in a build host and return its answer: in the build-runner service when
    BOSS_BUILD_HOST=runner and the runner is beating, else in this container (detached)."""
    lease = dict(lease or {})
    name = name_for(kind, key)
    if mode() == RUNNER:
        if runner_alive() or paths(name)["request"].exists():
            _submit_to_runner(name, kind, key, lease, on_rejoin, only_join=False)
            return _wait_runner(name, poll_seconds)
        log.warning("build_runner_absent name=%s — the build-runner service is not running; "
                    "this job runs in a build host in the api container instead, which an api "
                    "restart would end", name)
    return run_detached(key, kind=kind, lease=lease, argv=argv, poll_seconds=poll_seconds,
                        on_rejoin=on_rejoin)


def rejoin(kind: str, key: str, lease: dict[str, Any], *,
           poll_seconds: float = POLL_SECONDS,
           on_rejoin: Optional[Callable[[dict[str, Any]], Any]] = None) -> Optional[dict[str, Any]]:
    """The worker's re-ask after the API went away (X-Boss-Rejoin): JOIN the job if it is
    running or has answered, never start it. None: nothing to join (the caller says so)."""
    if not detached():
        return None
    lease = dict(lease or {})
    name = name_for(kind, key)
    if mode() == RUNNER and (runner_alive() or paths(name)["request"].exists()):
        if _submit_to_runner(name, kind, key, lease, on_rejoin, only_join=True) is None:
            return None
        return _wait_runner(name, poll_seconds)
    with _locked(name):
        if host_alive(name) is None:
            answer = _read_result(name)
            return _crash_check(answer) if answer is not None else None
        record = _read_json(paths(name)["pid"]) or {}
        _note_rejoin(name, lease, str(record.get("token") or ""), on_rejoin)
    return _wait_local(name, None, lease, None, poll_seconds)


# ── the build host itself ──────────────────────────────────────────────────────────────────


def child_main(name: str, execute: Callable[..., Any],
               on_crash: Optional[Callable[[BaseException], str]] = None,
               stdin: Any = None, *, pass_lease: bool = False) -> int:
    """The build host's body: read the lease from stdin, run the job, write the answer.
    `execute(job_id, token)`, or `execute(lease)` with pass_lease."""
    raw = (stdin or sys.stdin).read()
    try:
        lease = json.loads(raw) if raw else {}
    except ValueError:
        lease = {}
    if not isinstance(lease, dict):
        lease = {}
    try:
        if pass_lease:
            result = execute(lease)
        else:
            result = execute(str(lease.get("job_id") or ""),
                             str(lease.get("fencing_token") or lease.get("lease_token") or ""))
    except BaseException as exc:  # noqa: BLE001 — every ending is answered
        said = on_crash(exc) if on_crash is not None else f"{type(exc).__name__}: {exc}"
        write_result(name, {"crashed": True, "said": said})
        log.exception("build_host_crashed name=%s", name)
        return 1
    write_result(name, result)
    return 0
