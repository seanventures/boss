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

NOTHING IN A REQUEST IS EVER A COMMAND LINE. The build host's argv is fixed (HOST_ARGV); which
job it runs and under which lease arrive on its stdin. A request carries identifiers only (the
job kind, its id, the lease's ids and tokens), each held to a strict pattern, and an HMAC under a
key only the API and the runner hold (derived from the vault master key, which both containers
mount and the shared directory never holds). The runner refuses, logs and removes any request
that fails a check (admit_request), so a writer of the shared directory cannot start any work.
Everything else a job needs, the build host reads from the database.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, NamedTuple, Optional, Sequence

from .log_safe import log_safe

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

#: THE BUILD HOST'S COMMAND LINE, fixed: no part of it ever comes from a request.
HOST_ARGV: tuple[str, ...] = (sys.executable, "-m", "apps.api.build_host")

#: What a request may carry, and nothing else: identifiers held to strict patterns.
_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,159}")
_LEASE_VALUE_RE = re.compile(r"[A-Za-z0-9._:@+=/-]{0,256}")
LEASE_FIELDS = ("job_id", "fencing_token", "lease_token", "worker_id")
REQUEST_MAX_BYTES = 16 * 1024
REQUEST_KEY_LABEL = "build-runner/request/v1"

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


class BadHostedJob(ValueError):
    """A job id or lease that is not well formed: it never reaches a build host."""


class RequestRefused(Exception):
    """A request file the runner will not start (bad shape, unknown kind, forged signature)."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


class HostJob(NamedTuple):
    """One hosted job, validated: what a build host is told on its stdin."""
    kind: str
    key: str
    name: str
    lease: dict[str, str]


# ── mode ───────────────────────────────────────────────────────────────────────────────────


def mode() -> str:
    """``runner``, ``detached`` or ``""`` (in the request)."""
    raw = (os.environ.get(ENV_MODE) or "").strip().lower()
    if raw in OFF_VALUES:
        return ""
    if raw in (DETACHED, RUNNER):
        return raw
    log.warning("BOSS_BUILD_HOST=%r is not runner, detached or off; builds run in the request",
                log_safe(raw))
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


def _kind(kind: Any) -> str:
    """The known kind `kind` names (the constant, never the caller's string)."""
    for known in KINDS:
        if kind == known:
            return known
    raise BadHostedJob("not a job kind that runs in a build host")


def _key(key: Any) -> str:
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        raise BadHostedJob("a hosted job's id is letters, digits, '_' and '-' only")
    # Matched above, so it holds no line break; said again in a form log analysis can read.
    return key.replace("\r\n", "").replace("\n", "")


def valid_name(name: Any) -> bool:
    return isinstance(name, str) and bool(_NAME_RE.fullmatch(name))


def name_for(kind: str, key: str) -> str:
    """The file name of one hosted job. A code task keeps #639's (its run id)."""
    tag = _TAGS[_kind(kind)]
    return f"{tag}__{_key(key)}" if tag else _key(key)


def clean_lease(lease: Any, *, strict: bool = False) -> dict[str, str]:
    """The lease's identifiers (LEASE_FIELDS), each a short token of safe characters. Other
    fields are dropped, or refused when `strict` (a request file never holds them)."""
    if lease is None:
        lease = {}
    if not isinstance(lease, dict):
        raise BadHostedJob("a lease is an object")
    if strict and set(lease) - set(LEASE_FIELDS):
        raise BadHostedJob("a lease carries only " + ", ".join(LEASE_FIELDS))
    out: dict[str, str] = {}
    for field in LEASE_FIELDS:
        value = lease.get(field)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not _LEASE_VALUE_RE.fullmatch(value):
            raise BadHostedJob(f"the lease's {field} is not well formed")
        out[field] = value
    return out


def job_for(kind: str, key: str, lease: Any = None, *, strict: bool = False) -> HostJob:
    """A hosted job, validated (BadHostedJob otherwise)."""
    kind = _kind(kind)
    key = _key(key)
    return HostJob(kind, key, name_for(kind, key), clean_lease(lease, strict=strict))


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
    if not valid_name(name):
        raise BadHostedJob("not a build host name")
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


# ── the request's signature, and the runner's admission of a request ─────────────────────


def _request_key() -> bytes:
    """The key only the API and the runner hold: derived from the vault master key (both
    containers mount it; the shared directory never holds it)."""
    from ..identity import vault

    return vault.derived_key(REQUEST_KEY_LABEL)


def _signed_body(job: HostJob) -> bytes:
    return json.dumps({"v": 1, "kind": job.kind, "key": job.key, "name": job.name,
                       "lease": job.lease}, sort_keys=True, separators=(",", ":")).encode()


def sign_request(job: HostJob) -> str:
    return hmac.new(_request_key(), _signed_body(job), hashlib.sha256).hexdigest()


def _signature(job: HostJob) -> Optional[str]:
    """The request's signature, or None when this process holds no key (then the job runs in
    this container instead)."""
    try:
        return sign_request(job)
    except Exception:  # noqa: BLE001 — no master key here: no runner request either
        log.warning("build_request_unsigned name=%s — no request key in this container; the job "
                    "runs here", log_safe(job.name), exc_info=True)
        return None


def admit_request(path: Path) -> tuple[HostJob, dict[str, Any]]:
    """The runner's check of one request file: a well-formed name, a known kind, an id and lease
    of safe identifiers, and a signature under the request key. RequestRefused otherwise."""
    if path.is_symlink() or not path.is_file():
        raise RequestRefused("not a regular file")
    stem = path.stem
    if not valid_name(stem):
        raise RequestRefused("not a build host name")
    try:
        if path.stat().st_size > REQUEST_MAX_BYTES:
            raise RequestRefused("too large")
        request = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RequestRefused("not readable JSON") from exc
    if not isinstance(request, dict):
        raise RequestRefused("not a request object")
    try:
        job = job_for(request.get("kind"), request.get("key"), request.get("lease"),
                      strict=True)
    except BadHostedJob as exc:
        raise RequestRefused(str(exc)) from exc
    if job.name != stem or request.get("name") != stem:
        raise RequestRefused("its name is not its job's")
    starts = request.get("starts", 0)
    if not isinstance(starts, int) or isinstance(starts, bool) or not 0 <= starts <= 1000:
        raise RequestRefused("a bad start count")
    try:
        want = sign_request(job)
    except Exception as exc:  # noqa: BLE001 — no key: nothing can be admitted
        raise RequestRefused("the runner holds no request key") from exc
    if not hmac.compare_digest(want, str(request.get("sig") or "")):
        raise RequestRefused("its signature is not the API's")
    return job, request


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


def spawn(job: HostJob, *, argv: Optional[Sequence[str]] = None,
          boot: Optional[str] = None) -> subprocess.Popen:
    """Start the build host of `job` in a session of its own: the FIXED argv (HOST_ARGV; tests
    pass a stand-in), no shell, and the job and its lease on stdin (never argv or the
    environment, which other processes can read)."""
    files = paths(job.name)
    files["result"].unlink(missing_ok=True)
    env = dict(os.environ)
    env[ENV_CHILD] = "1"
    command = list(HOST_ARGV if argv is None else argv)
    logf = open(files["log"], "ab")  # noqa: SIM115 — handed to the child
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=logf,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                close_fds=True, env=env, shell=False)
    finally:
        logf.close()
    _write_json(files["pid"], {"pid": proc.pid, "start": _start_of(proc.pid), "name": job.name,
                               "boot": boot, "token": token_hash(job.lease), "at": time.time()})
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"kind": job.kind, "key": job.key,
                                     "lease": job.lease}).encode())
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        log.warning("build host of %s closed its stdin early", log_safe(job.name))
    log.info("build_host_started name=%s pid=%s", log_safe(job.name), proc.pid)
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
                "redelivery took is given back", log_safe(name))
    if on_rejoin is not None:
        try:
            on_rejoin(lease)
        except Exception:  # noqa: BLE001 — a refund never stops the join
            log.warning("could not give back the rejoined attempt of %s", log_safe(name),
                        exc_info=True)
    return True


def _wait_local(job: HostJob, proc: Optional[subprocess.Popen],
                argv: Optional[Sequence[str]], poll_seconds: float) -> dict[str, Any]:
    name = job.name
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
            proc = spawn(job, argv=argv)
        time.sleep(poll_seconds)
    return _crash_check(answer)


def run_detached(run_id: str, *, job_id: Optional[str] = None,
                 fencing_token: Optional[str] = None, argv: Optional[Sequence[str]] = None,
                 poll_seconds: float = POLL_SECONDS, kind: str = "code.task",
                 lease: Optional[dict[str, Any]] = None,
                 on_rejoin: Optional[Callable[[dict[str, Any]], Any]] = None) -> dict[str, Any]:
    """Run one hosted job in a build host IN THIS CONTAINER and return its answer (#639).

    A live build host of the job (one started by a request whose API worker has since died) is
    JOINED: this waits for it and returns its answer, and never starts a second one. A joined
    host that vanished without answering is replaced once by a fresh host (the run's own claim
    and resume decide what it repeats)."""
    job = job_for(kind, run_id, lease if lease is not None else
                  {"job_id": job_id or "", "fencing_token": fencing_token or ""})
    name = job.name
    proc: Optional[subprocess.Popen] = None
    with _locked(name):
        if host_alive(name) is None:
            proc = spawn(job, argv=argv)
        else:
            log.warning("build_host_joined name=%s — a build host is already running it; "
                        "waiting for its answer instead of starting the build again",
                        log_safe(name))
            record = _read_json(paths(name)["pid"]) or {}
            if _note_rejoin(name, job.lease, str(record.get("token") or ""), on_rejoin):
                _write_json(paths(name)["pid"], {**record, "token": token_hash(job.lease)})
    return _wait_local(job, proc, argv, poll_seconds)


def _submit_to_runner(job: HostJob, sig: str,
                      on_rejoin: Optional[Callable[[dict[str, Any]], Any]],
                      *, only_join: bool) -> Optional[str]:
    """Under the job's lock: join what is there, else (unless only_join) write the request.
    Returns "joined", "submitted", or None (only_join and nothing to join)."""
    name, lease = job.name, job.lease
    files = paths(name)
    with _locked(name):
        request = _read_json(files["request"])
        if isinstance(request, dict) or remote_alive(name) or (
                only_join and files["result"].exists()):
            if isinstance(request, dict) and _note_rejoin(
                    name, lease, str(request.get("token") or ""), on_rejoin):
                # A build the runner has to start again runs under the job's live lease.
                request.update({"kind": job.kind, "key": job.key, "name": name, "lease": lease,
                                "token": token_hash(lease), "rejoined_at": time.time(),
                                "sig": sig})
                _write_json(files["request"], request)
            log.warning("build_host_joined name=%s — the build runner is already running it; "
                        "waiting for its answer instead of starting the build again",
                        log_safe(name))
            return "joined"
        if only_join:
            return None
        files["result"].unlink(missing_ok=True)
        _write_json(files["request"], {"kind": job.kind, "key": job.key, "name": name,
                                       "lease": lease, "token": token_hash(lease),
                                       "at": time.time(), "starts": 0, "sig": sig})
        log.info("build_host_requested name=%s — the build runner starts it", log_safe(name))
        return "submitted"


def _wait_runner(name: str, poll_seconds: float) -> dict[str, Any]:
    files = paths(name)
    shown = log_safe(name)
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
                    raise BuildHostCrashed(f"the build runner dropped {shown} without an answer")
            else:
                vanished_since = None
        else:
            silent_since = silent_since or now
            if now - silent_since > runner_gone_seconds():
                raise BuildHostCrashed(
                    f"the build runner has not answered for {int(now - silent_since)} s; "
                    f"{shown} resumes from its checkpoint when the runner is back")
        time.sleep(poll_seconds)


def run_hosted(kind: str, key: str, lease: dict[str, Any], *,
               poll_seconds: float = POLL_SECONDS, argv: Optional[Sequence[str]] = None,
               on_rejoin: Optional[Callable[[dict[str, Any]], Any]] = None) -> dict[str, Any]:
    """Run one long job in a build host and return its answer: in the build-runner service when
    BOSS_BUILD_HOST=runner and the runner is beating, else in this container (detached).
    BadHostedJob for an id or lease that is not well formed."""
    job = job_for(kind, key, lease)
    name = job.name
    if mode() == RUNNER:
        if runner_alive() or paths(name)["request"].exists():
            sig = _signature(job)
            if sig is not None:
                _submit_to_runner(job, sig, on_rejoin, only_join=False)
                return _wait_runner(name, poll_seconds)
        else:
            log.warning("build_runner_absent name=%s — the build-runner service is not running; "
                        "this job runs in a build host in the api container instead, which an "
                        "api restart would end", log_safe(name))
    return run_detached(job.key, kind=job.kind, lease=job.lease, argv=argv,
                        poll_seconds=poll_seconds, on_rejoin=on_rejoin)


def rejoin(kind: str, key: str, lease: dict[str, Any], *,
           poll_seconds: float = POLL_SECONDS,
           on_rejoin: Optional[Callable[[dict[str, Any]], Any]] = None) -> Optional[dict[str, Any]]:
    """The worker's re-ask after the API went away (X-Boss-Rejoin): JOIN the job if it is
    running or has answered, never start it. None: nothing to join (the caller says so)."""
    if not detached():
        return None
    job = job_for(kind, key, lease)
    name = job.name
    if mode() == RUNNER and (runner_alive() or paths(name)["request"].exists()):
        sig = _signature(job)
        if sig is not None:
            if _submit_to_runner(job, sig, on_rejoin, only_join=True) is None:
                return None
            return _wait_runner(name, poll_seconds)
    with _locked(name):
        if host_alive(name) is None:
            answer = _read_result(name)
            return _crash_check(answer) if answer is not None else None
        record = _read_json(paths(name)["pid"]) or {}
        _note_rejoin(name, job.lease, str(record.get("token") or ""), on_rejoin)
    return _wait_local(job, None, None, poll_seconds)


# ── the build host itself ──────────────────────────────────────────────────────────────────


def read_job(stdin: Any = None) -> HostJob:
    """What a build host is told on its stdin ({kind, key, lease}), validated: BadHostedJob for
    anything else. Its argv says nothing (HOST_ARGV)."""
    raw = (stdin or sys.stdin).read(REQUEST_MAX_BYTES + 1)
    if len(raw) > REQUEST_MAX_BYTES:
        raise BadHostedJob("the build host's job is too large")
    try:
        told = json.loads(raw) if raw else None
    except ValueError as exc:
        raise BadHostedJob("the build host's job is not JSON") from exc
    if not isinstance(told, dict):
        raise BadHostedJob("the build host was not told its job")
    return job_for(told.get("kind"), told.get("key"), told.get("lease"), strict=True)


def child_main(job: HostJob, execute: Callable[..., Any],
               on_crash: Optional[Callable[[BaseException], str]] = None,
               *, pass_lease: bool = False) -> int:
    """The build host's body: run the job (read_job), write the answer.
    `execute(job_id, token)`, or `execute(lease)` with pass_lease."""
    name, lease = job.name, dict(job.lease)
    try:
        if pass_lease:
            result = execute(lease)
        else:
            result = execute(str(lease.get("job_id") or ""),
                             str(lease.get("fencing_token") or lease.get("lease_token") or ""))
    except BaseException as exc:  # noqa: BLE001 — every ending is answered
        said = on_crash(exc) if on_crash is not None else f"{type(exc).__name__}: {exc}"
        write_result(name, {"crashed": True, "said": said})
        log.exception("build_host_crashed name=%s", log_safe(name))
        return 1
    write_result(name, result)
    return 0
