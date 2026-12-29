"""THE COMPLEX-APP GATE (tier A of the end-to-end release gate). No model is called.

    scripts/e2e-gate.sh complex_app [--boss-root DIR] [--image IMAGE] [--keep] [--only GROUP]

WHY. Building Marquee Retail (a multi-package store: an npm-workspaces monorepo with a Next.js
storefront, a Node API on Postgres with migrations and seed data, a root boss.preview.command and
a Playwright suite) hit a run of PLATFORM failures that every smaller gate passed through
(the build's gap list, G18-G27, and its interventions log): the sandbox could not
resolve build-services (G21), a test's own random-port listener was refused (G22), a red build
was recorded as "passed its gates" (G22), the preview started apps/api instead of the declared web
app (G23) and probed the internal API first (G25), Playwright could not install its browser
(G24), the preview lived on the build's database, which BOSS dropped under it while its probe of
`/` saw nothing wrong (G27), the stage context grew past the model's limit (G18), host sleeps
expired the live build's lease (#634), API worker restarts killed builds (#629), and a planned
package never got built (G20). This gate drives that SHAPE of app through BOSS's real code so
none of them comes back silently.

WHAT RUNS. A throwaway container of the installed API image, started through THIS checkout's
sandbox entrypoint as root with NET_ADMIN: the build uid pool is really fenced on a private
Docker network (Docker's embedded DNS and its DNAT are really there), the Acceptance range is
sealed, and the driver then runs as `boss`. Beside it, the BOSS database (5432) and a separate
build-services Postgres (5433, `build-services` on the network), as an install has them. The
engine is BOSS's scripted conformance engine (services/scripted_engine.py) playing the fixture
tests/e2e/fixtures/complex-retail/store with that fixture's own plan (design.txt). GitHub is the
local one (remote.py). The sandbox reaches npm only through an allow-listed CONNECT proxy on this
container's own network address, as builds reach boss-egress on an install.

THE CHECKS (one row each; GROUP is what --only selects):
  sandbox    1. a sandbox uid resolves build-services and reaches its 5433; the BOSS database's
                5432, the metadata address and a control-plane loopback port stay refused.
                A test's own ephemeral (listen(0)) listener answers it.
  build      2. a full governed build of the monorepo: the stages run, the tests run against the
                build's own Postgres, all three packages reach the pull request, and the app-start
                proof serves the declared web app. A host sleep mid-build (its lease run out,
                another worker slot reclaiming it) keeps the live build: no attempt spent, the
                redelivery joins it, the build finishes.
             3. an injected red test is never "passed"; a planned package with no files is
                never a clean pass.
  preview    4. the preview runs the root declaration (not apps/api), gets its own database
                with the seeded catalogue, serves `/` from the declared web app, keeps serving
                when the build's database is dropped, and its health check catches a dead API.
  playwright 5. Playwright's browser is BOSS's shared cache, linked into the run's own browsers
                directory (no EACCES, no download), and the app's Playwright suite runs as the
                sandbox uid.
  context    6. an oversized stage prompt through the real Claude Code agent (a stand-in CLI
                that answers "Prompt is too long" once): compacted and retried once, not failed.
  hygiene    7. nothing BOSS started is left running: no sandbox-uid process, no orphaned
                owned tree.

EXPECTED FAILURES. Some rows depend on fixes landing in parallel workstreams. They are listed in
XFAIL below with the gap and the workstream, reported KNOWN-FAIL (never relaxed, never hidden),
and do not fail the gate; the day one passes its row says so, and it comes off the list. API
worker restarts (#629) are held by the P0 test apps/api/tests/test_a_stalled_api_worker_is_not_
killed.py; this gate covers the redelivery half (row "a host sleep keeps the live build").

    python3 tests/e2e/gate/complex_app.py --out results.json   (inside the gate container only)
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import select
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import engines  # noqa: E402 — the same world (schema, project, local GitHub) as the engines gate

FIXTURE_ROOT = HERE.parent / "fixtures" / "complex-retail"
FIXTURE = FIXTURE_ROOT / "store"
DESIGN = FIXTURE_ROOT / "design.txt"
OWNER = engines.OWNER
SEED_MARK = "Lumen Desk Lamp"
SANDBOX_UIDS = range(61000, 62000)
#: The hosts a sandboxed install may reach through the gate's proxy (an install's boss-egress
#: allow-lists the package registries the same way).
PROXY_ALLOW = ("registry.npmjs.org",)
RESULTS: list[dict[str, Any]] = []

#: ROWS WHOSE FIX IS IN FLIGHT: check name -> the gap and the workstream that fixes it. Take a row
#: off the day its fix merges (its row then says "expected to fail but PASSED").
XFAIL: dict[str, str] = {
    "sandbox: a test's own ephemeral listener answers":
        "G22 (sandbox loopback ports) — workstream 2, feat/build-resilience",
    "build: the app-start proof serves the declared web app":
        "G25 (a declared command's internal API probed before $PORT) — workstream 3, "
        "feat/preview-isolation-and-contract",
    "build: the known-good monorepo passes every gate and opens its pull request":
        "G25 (its app-start proof fails on the internal API's port) — workstream 3, "
        "feat/preview-isolation-and-contract",
    "gates: a planned package with no files is never a clean pass":
        "G20 (package coverage at PR time) — workstream 4, feat/honest-gates",
    "preview: serves / with the seeded catalogue from the declared web app":
        "G25 (preview discovery probes the first listener) — workstream 3, "
        "feat/preview-isolation-and-contract",
    "preview: keeps serving when the build's database is dropped":
        "G27 (the preview's database lifetime) — workstream 3, feat/preview-isolation-and-contract",
    "preview: its health check catches a dead API":
        "G27 (the preview probe reads / only) — workstream 3, feat/preview-isolation-and-contract",
}


def say(*parts: Any) -> None:
    print(" ".join(str(p) for p in parts), flush=True)


class CheckFailed(AssertionError):
    pass


class NotReached(Exception):
    """The step this row needs did not happen (an earlier row failed)."""


def need(cond: Any, why: str) -> None:
    if not cond:
        raise CheckFailed(why)


def row(name: str, fn: Callable[[], Any]) -> bool:
    """One assertion, one row; a broken check is a failed row, never a crash of the gate."""
    started = time.monotonic()
    status, detail = "PASS", ""
    try:
        detail = str(fn() or "")
    except NotReached as exc:
        status, detail = "FAIL", f"not reached: {exc}"
    except CheckFailed as exc:
        status, detail = "FAIL", str(exc)
    except Exception as exc:  # noqa: BLE001
        tb = traceback.extract_tb(exc.__traceback__)
        where = next((f"{Path(f.filename).name}:{f.lineno}" for f in reversed(tb)), "")
        status, detail = "FAIL", f"{type(exc).__name__}: {exc} ({where})"
        traceback.print_exc()
    why = XFAIL.get(name)
    if why:
        if status == "FAIL":
            status, detail = "KNOWN-FAIL", f"[expected-fail: {why}] {detail}"
        else:
            detail += f" [listed as expected-fail ({why}) but PASSED: take it off XFAIL]"
    entry = {"check": name, "bug": "complex_app", "status": status,
             "detail": " ".join(detail.split())[:700],
             "seconds": round(time.monotonic() - started, 1)}
    RESULTS.append(entry)
    say(f"[gate] {status:10} {name} ({entry['seconds']}s) {entry['detail'][:400]}")
    return status == "PASS"


# ── The sandbox's way out: an allow-listed CONNECT proxy (boss-egress's role) ─────────────────

class ConnectProxy:
    """HTTPS CONNECT to allow-listed hosts only, on this container's own network address (the
    fence lets the build uids reach 8091 there, as it lets them reach boss-egress)."""

    def __init__(self, port: int = 8091):
        self.refused: list[str] = []
        self.tunnels = 0
        proxy = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                line = self.rfile.readline(4096).decode("latin-1").strip()
                while self.rfile.readline(4096) not in (b"\r\n", b"\n", b""):
                    pass
                parts = line.split()
                if len(parts) < 2 or parts[0] != "CONNECT":
                    self.wfile.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                    return
                host, _, port_s = parts[1].rpartition(":")
                if host not in PROXY_ALLOW or port_s != "443":
                    proxy.refused.append(parts[1])
                    self.wfile.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    return
                try:
                    upstream = socket.create_connection((host, 443), timeout=30)
                except OSError:
                    self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    return
                proxy.tunnels += 1
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                pair = (self.connection, upstream)
                try:
                    while True:
                        ready, _, _ = select.select(pair, [], [], 120)
                        if not ready:
                            break
                        for s in ready:
                            data = s.recv(65536)
                            if not data:
                                return
                            (upstream if s is self.connection else self.connection).sendall(data)
                except OSError:
                    pass
                finally:
                    upstream.close()

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.address = socket.gethostbyname(socket.gethostname())
        self.server = Server((self.address, port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://{self.address}:{port}"

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.server.shutdown()
            self.server.server_close()


# ── Helpers ───────────────────────────────────────────────────────────────────────────────────

def fixture_files(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*")) if p.is_file() and "node_modules" not in p.parts}


def fixture_variant(work: Path, name: str, *, add: Optional[dict[str, str]] = None,
                    drop: tuple[str, ...] = ()) -> Path:
    """A copy of the fixture with files added or whole folders left out."""
    dest = work / "fixtures" / name
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(FIXTURE, dest, ignore=shutil.ignore_patterns("node_modules", ".next"))
    for rel in drop:
        shutil.rmtree(dest / rel, ignore_errors=True)
    for rel, body in (add or {}).items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_text(body, encoding="utf-8")
    return dest


def http(url: str, timeout: float = 10.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 — the gate's own
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def sandbox_processes() -> list[str]:
    """Every process in this container running as a sandbox uid: `pid uid cmdline`."""
    out = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            uid = next(int(line.split()[1]) for line in (entry / "status").read_text().splitlines()
                       if line.startswith("Uid:"))
            if uid not in SANDBOX_UIDS:
                continue
            cmd = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            out.append(f"{entry.name} uid={uid} {cmd.strip()[:120]}")
        except (OSError, StopIteration, ValueError):
            continue
    return out


class Gate:
    def __init__(self, pg_url: str, work: Path):
        self.work = work
        os.environ.setdefault("BOSS_E2E_GATE_DB_NAME", "boss_test_e2egate_complex")
        # The proxy first: BOSS reads BOSS_EGRESS_CONNECT_PROXY when it fences a spawn.
        self.proxy = ConnectProxy()
        os.environ["BOSS_EGRESS_CONNECT_PROXY"] = self.proxy.url
        self.world = engines.World(pg_url, work)
        self.engine = self.world.engine
        self.text = self.world.text
        self.project = self.world.project
        self.builds: dict[str, dict[str, Any]] = {}
        self.preview: dict[str, Any] = {}
        self.released: list[str] = []

    def close(self) -> None:
        from boss_engine.services import build_services, owned_process, sandbox_identity

        with contextlib.suppress(Exception):
            self.stop_previews()
        for owner in list(self.released):
            with contextlib.suppress(Exception):
                owned_process.terminate_owner(owner, reason="gate_end", grace=2.0)
            with contextlib.suppress(Exception):
                sandbox_identity.release(owner)
            with contextlib.suppress(Exception):
                build_services.teardown(owner, reason="gate_end")
        self.world.close()
        self.proxy.close()

    def stop_previews(self) -> list[str]:
        from boss_engine.services import preview_service

        with self.engine.begin() as c:
            ids = [r[0] for r in c.execute(self.text(
                "SELECT id FROM app_previews WHERE project_id = :p AND pid IS NOT NULL"),
                {"p": self.project}).all()]
        for pid in ids:
            with contextlib.suppress(Exception):
                preview_service.stop_preview(self.engine, pid)
        return ids

    # -- running a command as a sandbox uid (a build's own identity) -----------------------------
    @contextlib.contextmanager
    def sandbox(self, tag: str):
        from boss_engine.services import owned_process, sandbox_identity

        owner_id = f"crun_cx{tag}{uuid.uuid4().hex[:8]}"
        self.released.append(owner_id)
        with owned_process.owner_scope("code_run", owner_id, project_id=self.project, fresh=True), \
                sandbox_identity.bind(owner_id, project_id=self.project) as ident:
            if ident is None:
                raise CheckFailed("sandbox isolation is off: the gate must run in the api image "
                                  "with BOSS_SANDBOX_ISOLATION=required")
            yield owner_id, ident

    # -- 1. sandbox network ----------------------------------------------------------------------
    def check_sandbox(self) -> None:
        from boss_engine.services import owned_process

        pg_host = (os.environ["BOSS_E2E_GATE_PG_URL"].rpartition("@")[2].split(":")[0]
                   .split("/")[0])
        # A control-plane loopback service (as the API's own 127.0.0.1 listeners are).
        cp = socket.socket()
        cp.bind(("127.0.0.1", 0))
        cp.listen(8)
        cp_port = cp.getsockname()[1]
        probe = r"""
import json, socket, sys
out = {}
def attempt(key, fn):
    try:
        out[key] = fn()
    except Exception as exc:
        out[key] = f"error: {type(exc).__name__}: {exc}"
def connect(host, port):
    def go():
        socket.create_connection((host, port), timeout=6).close()
        return "connected"
    return go
def own_listener():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(4)
    port = s.getsockname()[1]
    c = socket.create_connection(("127.0.0.1", port), timeout=6); c.close(); s.close()
    return f"connected on {port}"
attempt("resolve", lambda: sorted({a[4][0] for a in socket.getaddrinfo("build-services", 5433, socket.AF_INET)}))
attempt("build_services", connect("build-services", 5433))
attempt("boss_database", connect(sys.argv[1], 5432))
attempt("metadata", connect("169.254.169.254", 80))
attempt("control_plane_loopback", connect("127.0.0.1", int(sys.argv[2])))
attempt("own_listener", own_listener)
print(json.dumps(out))
"""
        got: dict[str, Any] = {}
        try:
            with self.sandbox("net") as (_owner, ident):
                done = owned_process.run(["python3", "-I", "-c", probe, pg_host, str(cp_port)],
                                         capture_output=True, text=True, timeout=60)
                got = json.loads((done.stdout or "{}").strip().splitlines()[-1] or "{}")
                got["uid"] = ident.uid
        finally:
            cp.close()
        say("[gate] sandbox probe:", json.dumps(got))

        def refused(key: str) -> bool:
            return "ConnectionRefusedError" in str(got.get(key))

        def dns_and_ports() -> str:
            need(isinstance(got.get("resolve"), list) and got["resolve"],
                 f"a sandbox uid cannot resolve build-services (G21): {got.get('resolve')}")
            need(got.get("build_services") == "connected",
                 f"build-services:5433 is not reachable from the sandbox: {got.get('build_services')}")
            for key in ("boss_database", "metadata", "control_plane_loopback"):
                need(refused(key), f"{key} was not refused to the sandbox uid: {got.get(key)}")
            return (f"uid {got.get('uid')} resolved build-services {got['resolve']}, reached 5433; "
                    "5432, metadata and a control-plane loopback port refused")

        row("sandbox: DNS resolves and forbidden ports stay refused", dns_and_ports)

        def own_listener() -> str:
            need(str(got.get("own_listener", "")).startswith("connected"),
                 f"a test's listen(0) socket refused its own client: {got.get('own_listener')}")
            return str(got["own_listener"])

        row("sandbox: a test's own ephemeral listener answers", own_listener)

    # -- 2/3. governed builds --------------------------------------------------------------------
    def run_build(self, *, tag: str, fixture: Path, instructions: str, criteria: list[str],
                  sleep_test: bool = False) -> dict[str, Any]:
        from boss_engine.config import get_settings
        from boss_engine.services import code_task_service, scripted_engine
        from boss_engine.services.jobs import JobLeaseService
        from boss_engine.services.llm_telemetry import clear_llm_context

        os.environ.update({"BOSS_SCRIPTED_ENGINE": "1", "BOSS_SCRIPTED_FAULTS": "",
                           "BOSS_SCRIPTED_CAPS": "", "BOSS_SCRIPTED_FIXTURE": str(fixture),
                           "BOSS_SCRIPTED_APP_DIR": "", "BOSS_SCRIPTED_DESIGN": str(DESIGN)})
        scripted_engine.reset()
        repo = f"lumen-{tag}-{uuid.uuid4().hex[:6]}"
        bare = self.world.hub.seed(OWNER, repo, {"README.md": f"# {repo}\n\nLumen Market.\n"})
        settings = get_settings().model_copy(update={
            "enable_code_task": True, "governed_coding_pipeline": True,
            "github_token": "gate-local-token",
            "code_agent_engine": "scripted", "code_review_engine": "scripted",
            "target_github_owner": OWNER, "target_github_repo": repo, "quality_bar": "standard",
        })
        jobs = JobLeaseService(settings)
        t = self.text
        with self.engine.begin() as c:
            run_id = code_task_service.start_code_task(
                c, project_id=self.project, task_id=None, title=f"Lumen Market store ({tag})",
                instructions=instructions, acceptance_criteria=criteria,
                test_commands=["npm test"], owner=OWNER, repo=repo, base_branch="main",
                finalize_ctx={"app_name": "lumen"}, jobs=jobs,
                model_config={"default": "scripted"}, open_pr=True, allow_duplicate=True,
                profile="balanced", risk_tier=1)
        out: dict[str, Any] = {"run_id": run_id, "repo": repo, "bare": bare, "error": None}
        started = time.monotonic()

        def execute(job_id: Optional[str] = None, token: Optional[str] = None) -> None:
            try:
                out.setdefault("answers", []).append(code_task_service.run_code_task(
                    self.engine, settings, jobs, run_id, job_id=job_id, fencing_token=token))
            except Exception as exc:  # noqa: BLE001 — the run's record says what happened
                out["error"] = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
            finally:
                clear_llm_context()

        if not sleep_test:
            execute()
        else:
            out["sleep"] = self._sleep_through(run_id, jobs, execute)
        out["seconds"] = round(time.monotonic() - started, 1)
        with self.engine.begin() as c:
            out["run"] = dict(c.execute(t("SELECT * FROM code_task_runs WHERE id=:i"),
                                        {"i": run_id}).mappings().one())
            out["events"] = [dict(r) for r in c.execute(t(
                "SELECT event_type, data FROM events WHERE entity_id=:i ORDER BY created_at, id"),
                {"i": run_id}).mappings()]
            gate_row = c.execute(t("SELECT status, gates_passed, gates_failed FROM quality_gates "
                                   "WHERE code_task_run_id=:i"), {"i": run_id}).mappings().first()
        out["quality"] = dict(gate_row) if gate_row else {}
        out["gates"] = {**{g: True for g in (gate_row or {}).get("gates_passed") or []},
                        **{g: False for g in (gate_row or {}).get("gates_failed") or []}}
        out["script"] = [dict(x) for x in scripted_engine.run_state(run_id).calls]
        out["stages"] = engines.stages_run(out)
        # What a reader needs to see why a row failed, and nothing that could hold a secret.
        kept = {"run_id": run_id, "seconds": out["seconds"], "error": out["error"],
                "stages": out["stages"], "gates": out["gates"], "sleep": out.get("sleep"),
                "run": {k: out["run"].get(k) for k in ("status", "phase", "pull_request_url",
                                                       "failure_reason")},
                "events": [e["event_type"] for e in out["events"]],
                "commands": [{k: (e.get("data") or {}).get(k) for k in ("label", "exit_code",
                                                                       "seconds")}
                             for e in out["events"] if e["event_type"].startswith("sandbox.command")]}
        (self.work / f"build-{tag}.json").write_text(json.dumps(kept, default=str, indent=1))
        return out

    def _sleep_through(self, run_id: str, jobs, execute) -> dict[str, Any]:
        """THE HOST SLEEPS MID-BUILD (#634, 2026-12-27 overnight builds): worker A holds the
        build's job; the lease runs out while the build still executes (a 67-minute lid close,
        twice); worker slots B and C reclaim the job. Each reclaim must keep the attempt, the
        first one's redelivery must JOIN the live execution, and the build must finish."""
        from boss_engine.services import run_liveness
        from boss_engine.services.jobs import JobLeaseService

        t = self.text
        seen: dict[str, Any] = {"reclaims": [], "joined": False}
        with self.engine.begin() as c:
            jid = c.execute(t("SELECT id FROM jobs WHERE kind = 'code.task' AND "
                              "payload->>'run_id' = :r ORDER BY created_at LIMIT 1"),
                            {"r": run_id}).scalar()
            if jid is None:
                jid = f"job_cx_{uuid.uuid4().hex[:12]}"
                c.execute(t("INSERT INTO jobs (id, project_id, kind, status, payload, attempt, "
                            "max_attempts, on_behalf_of, chain, on_behalf_system) VALUES (:j, :p, "
                            "'code.task', 'queued', CAST(:pl AS jsonb), 0, 3, 'sys_worker', "
                            "'[]'::jsonb, true)"),
                          {"j": jid, "p": self.project, "pl": json.dumps({"run_id": run_id})})
            c.execute(t("UPDATE jobs SET status = 'leased', lease_owner = 'gate-worker-a', "
                        "attempt = GREATEST(attempt, 1), lease_expires_at = now() + interval "
                        "'300 seconds', heartbeat_at = now() WHERE id = :j"), {"j": jid})
            seen["attempt_before"] = c.execute(t("SELECT attempt FROM jobs WHERE id = :j"),
                                               {"j": jid}).scalar()
        seen["job_id"] = jid
        first = threading.Thread(target=execute, kwargs={"job_id": jid}, daemon=True)
        first.start()
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            with self.engine.begin() as c:
                if run_liveness.executing(c, run_id):
                    break
            time.sleep(0.5)
        else:
            seen["never_executing"] = True
        second = None
        service = JobLeaseService(self.world_settings())
        for wake in range(2):
            if not first.is_alive():
                break
            with self.engine.begin() as c:
                c.execute(t("UPDATE jobs SET lease_expires_at = now() - interval '67 minutes' "
                            "WHERE id = :j"), {"j": jid})
            got = None
            for _ in range(15):
                with self.engine.begin() as c:
                    got = service.claim_job(c, f"gate-worker-{'bc'[wake]}", ["code.task"], 300)
                if got is None or got["id"] == jid:
                    break
            seen["reclaims"].append({"wake": wake, "got": bool(got and got["id"] == jid),
                                     "attempt": (got or {}).get("attempt"),
                                     "live": first.is_alive()})
            if got and got["id"] == jid and second is None:
                second = threading.Thread(target=execute, kwargs={
                    "job_id": jid, "token": got.get("lease_token")}, daemon=True)
                second.start()
            time.sleep(3)
        first.join(900)
        if second is not None:
            second.join(120)
        with self.engine.begin() as c:
            job = dict(c.execute(t("SELECT status, attempt, last_error FROM jobs WHERE id = :j"),
                                 {"j": jid}).mappings().one())
            kinds = [r[0] for r in c.execute(t(
                "SELECT event_type FROM events WHERE entity_id IN (:j, :r)"),
                {"j": jid, "r": run_id}).all()]
        seen.update(job=job, joined="code_task.redelivery_joined" in kinds,
                    reclaimed_live=any(k == "job.lease_reclaimed" for k in kinds),
                    still_running=first.is_alive())
        return seen

    def world_settings(self):
        from boss_engine.config import get_settings

        return get_settings()

    def check_builds(self) -> None:
        criteria = ["GET /api/products answers the seeded catalogue from PostgreSQL",
                    "apps/web renders the catalogue at / from the API",
                    "packages/shared formatPrice is used by the API",
                    "a root boss.preview.command starts the storefront on $PORT"]
        instructions = (
            "Build Lumen Market, an npm-workspaces monorepo with three packages: apps/api (a Node "
            "API on PostgreSQL with numbered migrations in db/migrations and seed data in "
            "db/seed), apps/web (a Next.js storefront that renders the catalogue at /) and "
            "packages/shared (formatPrice, used by both). Unit tests under node --test against "
            "the build's PostgreSQL; browser tests under Playwright in e2e/. A root "
            "boss.preview.command migrates, seeds, starts the API and then the storefront on $PORT.")
        clean: dict[str, Any] = {}

        def full_build() -> str:
            b = self.run_build(tag="clean", fixture=FIXTURE, instructions=instructions,
                               criteria=criteria, sleep_test=True)
            clean.update(b)
            state = b["run"].get("state") or {}
            bad = []
            for stage in ("write_tests", "implement"):
                if stage not in b["stages"]:
                    bad.append(f"stage {stage} never ran (ran: {b['stages']})")
            if not any(s in b["stages"] for s in ("review_code", "review_panel")):
                bad.append(f"no review ran (ran: {b['stages']})")
            decided = state.get("build_database") or {}
            if not (decided.get("postgres") or "postgres" in (decided.get("services") or [])):
                bad.append(f"the build got no Postgres: build_database={state.get('build_database')}")
            # The suites of every package, on the build's own database (the app-start proof and
            # the pull request are rows of their own).
            for gate in ("written_tests_pass", "nothing_broke", "code_review_passed"):
                if b["gates"].get(gate) is not True:
                    bad.append(f"gate {gate} did not pass (gates {b['gates']})")
            files = self._branch_files(b)
            for pkg in ("apps/api/", "apps/web/", "packages/shared/", "db/migrations/",
                        "boss.preview.command"):
                if not any(f.startswith(pkg) for f in files):
                    bad.append(f"{pkg} is not on the build's branch")
            if bad:
                # What the build's own commands said: the last one that failed.
                failed = [e.get("data") or {} for e in b["events"]
                          if e["event_type"] in ("sandbox.command", "code_task.install_failed")
                          and (e.get("data") or {}).get("exit_code") not in (0, None)
                          or e["event_type"] == "code_task.install_failed"]
                from boss_engine.services import build_services

                if failed:
                    said = build_services.scrub(json.dumps(failed[-1], default=str))
                    bad.insert(0, f"last failing command: {str(said)[:300]}")
                verify = str(state.get("last_verify_output") or "")
                if verify:
                    tail = " ".join(str(build_services.scrub(verify)).split())[-500:]
                    bad.insert(0, f"verify said: ...{tail}")
            need(not bad, "; ".join(bad))
            return (f"{b['seconds']}s, stages {b['stages']}, tests green on its Postgres, "
                    f"{len(files)} files on the branch")

        row("build: a governed build of the monorepo runs its stages on its own Postgres",
            full_build)

        def serves() -> str:
            if not clean:
                raise NotReached("the governed build did not run")
            checks = [e.get("data") or {} for e in clean["events"]
                      if e["event_type"] == "code_task.app_serve_checked"]
            need(checks, "the app-start proof never ran on a build that declares "
                         "boss.preview.command")
            last = checks[-1]
            need(last.get("ok") is True, f"the app-start proof failed: "
                 f"{json.dumps(last, default=str)[:400]}")
            return f"served: {json.dumps(last, default=str)[:200]}"

        row("build: the app-start proof serves the declared web app", serves)

        def sleep_kept() -> str:
            s = clean.get("sleep")
            if not s:
                raise NotReached("the governed build did not run")
            need(not s.get("never_executing"), "the build never started executing")
            need(s["reclaims"], "the build ended before any simulated sleep")
            need(all(r["got"] for r in s["reclaims"]),
                 f"a reclaim did not get the live build's job back: {s['reclaims']}")
            need(all(r["attempt"] == s["attempt_before"] for r in s["reclaims"]),
                 f"a lease that ran out while the host slept spent an attempt: "
                 f"{s['attempt_before']} -> {[r['attempt'] for r in s['reclaims']]}")
            need(s["joined"], "the redelivery did not join the live execution "
                              "(no code_task.redelivery_joined)")
            need(s["job"]["status"] != "deadlettered", f"the job was retired: {s['job']}")
            need(not s["still_running"], "the build did not finish")
            status = clean["run"].get("status")
            need(status not in ("cancelled", "deadlettered") and
                 "lease" not in str(clean["run"].get("error") or "").lower(),
                 f"the live build was ended by its lease: {status} {clean['run'].get('error')}")
            return (f"{len(s['reclaims'])} sleeps, attempt stayed {s['attempt_before']}, "
                    f"redelivery joined, build {status}")

        row("lease: a host sleep keeps the live build", sleep_kept)

        def opens_pr() -> str:
            if not clean:
                raise NotReached("the governed build did not run")
            run = clean["run"]
            failing = [g for g, ok in clean["gates"].items() if not ok]
            need(run.get("status") == "completed" and run.get("pull_request_url") and not failing,
                 f"{run.get('status')}, PR {run.get('pull_request_url')}, failing gates {failing}")
            return f"completed, every gate passed, PR {run.get('pull_request_url')}"

        row("build: the known-good monorepo passes every gate and opens its pull request",
            opens_pr)

        red_body = ('import { test } from "node:test";\nimport assert from "node:assert/strict";\n\n'
                    '// INJECTED BY THE COMPLEX-APP GATE: red whatever the implementation does.\n'
                    'test("the injected red test", () => {\n'
                    '  assert.equal(1, 2, "injected red: no fix round can make this pass");\n});\n')

        def red_never_passes() -> str:
            from boss_engine.services import code_task_service

            # Without the storefront: this row is about the test gate, and Next.js is the
            # slowest part of an install and of the app-start proof.
            fixture = fixture_variant(self.work, "red", drop=("apps/web",), add={
                "apps/api/test/zz-injected-red.test.mjs": red_body})
            b = self.run_build(tag="red", fixture=fixture, instructions=instructions,
                               criteria=criteria)
            run, state = b["run"], (b["run"].get("state") or {})
            bad = []
            if state.get("tests_passed") is True:
                bad.append("tests_passed is true with a red test in the suite")
            if (b["quality"].get("status") or "") in ("passed", "pass") or (
                    b["gates"] and all(b["gates"].values())):
                bad.append(f"the quality gates say passed: {b['quality']}")
            claimed = None
            try:
                code_task_service.refuse_finished_retry(run)
            except code_task_service.RetryRefused as exc:
                claimed = str(exc)
            if claimed and "passed its gates" in claimed:
                bad.append("a retry is refused because the build 'passed its gates'")
            need(not bad, "; ".join(bad) + f" (status {run.get('status')})")
            return (f"{run.get('status')}, tests_passed={state.get('tests_passed')}, "
                    f"failing gates {[g for g, ok in b['gates'].items() if not ok]}")

        row("gates: an injected red test is never passed", red_never_passes)

        def missed_package() -> str:
            fixture = fixture_variant(self.work, "no-web", drop=("apps/web",))
            b = self.run_build(tag="noweb", fixture=fixture, instructions=instructions,
                               criteria=criteria)
            run = b["run"]
            files = self._branch_files(b)
            need(not any(f.startswith("apps/web/") for f in files),
                 "the fixture variant still wrote apps/web")
            said = json.dumps([e for e in b["events"]], default=str)
            # NOT JUDGED BY THE RUN'S END STATE: it also fails today for an unrelated reason
            # (the app-start proof, G25). The planned package missing from the diff must itself
            # be what BOSS names: a failing gate, or a coverage / follow-up / acceptance finding.
            failing = [g for g, ok in b["gates"].items() if not ok]
            names_it = any("package" in g or "coverage" in g or "plan" in g for g in failing) or any(
                "apps/web" in json.dumps(e.get("data") or {}, default=str)
                for e in b["events"] if any(k in e["event_type"] for k in (
                    "coverage", "package", "followup", "deferred", "acceptance", "missing")))
            need(names_it,
                 f"the plan names apps/web and nothing was built there, but no gate or finding "
                 f"says so ({run.get('status')}, failing gates {failing}; {len(said)} bytes of "
                 "events)")
            return f"{run.get('status')}; the missing package is named"

        row("gates: a planned package with no files is never a clean pass", missed_package)

    def _branch_files(self, b: dict[str, Any]) -> list[str]:
        bare = str(b["bare"])
        heads = subprocess.run(["git", "--git-dir", bare, "for-each-ref", "--format=%(refname:short)",
                                "refs/heads"], capture_output=True, text=True).stdout.split()
        files: set[str] = set()
        for head in heads:
            if head == "main":
                continue
            listed = subprocess.run(["git", "--git-dir", bare, "ls-tree", "-r", "--name-only", head],
                                    capture_output=True, text=True).stdout.split()
            files.update(listed)
        return sorted(files)

    # -- 4. the preview ----------------------------------------------------------------------------
    def check_preview(self) -> None:
        from boss_engine.config import Settings
        from boss_engine.services import build_services, owned_process, preview_service

        run_id = f"crun_cxprev{uuid.uuid4().hex[:8]}"
        self.released.append(run_id)
        tree = Path(tempfile.gettempdir()) / "boss-sandboxes" / run_id
        shutil.rmtree(tree, ignore_errors=True)
        shutil.copytree(FIXTURE, tree, ignore=shutil.ignore_patterns("node_modules", ".next"))
        lineage = sorted(fixture_files(FIXTURE))
        prep: dict[str, Any] = {}

        def declared() -> str:
            plan = preview_service.how_app_runs(tree, lineage)
            need(plan is not None and plan.source == "declared" and plan.declared_in == ".",
                 f"how_app_runs did not answer with the root declaration: {plan}")
            command = preview_service.local_preview_command(tree, lineage, "apps/api")
            need(command == plan.command, f"the preview launcher and how_app_runs disagree: "
                 f"{command} vs {plan.command}")
            shell = " ".join(command)
            need("next start" in shell and "ts-node" not in shell
                 and not shell.split("&&")[0].strip().startswith("cd apps/api"),
                 f"the preview would not start the declared web app: {shell[:300]}")
            return "the root boss.preview.command, even with a run that names apps/api"

        row("preview: runs the root declaration, not the folder a stale run names", declared)

        def start() -> dict[str, Any]:
            # What the build leaves in its retained workspace: the tree and its node_modules.
            done = subprocess.run(["npm", "ci", "--no-audit", "--no-fund", "--loglevel=error"],
                                  cwd=tree, capture_output=True, text=True, timeout=600,
                                  env={**os.environ, "npm_config_cache": str(self.work / "npm")})
            need(done.returncode == 0, f"npm ci of the fixture failed: {done.stderr[-400:]}")
            with self.engine.begin() as c:
                c.execute(self.text(
                    "INSERT INTO code_task_runs (id, project_id, status, phase, title, state) "
                    "VALUES (:i, :p, 'completed', 'done', 'Lumen Market store (preview)', "
                    "CAST(:s AS jsonb))"),
                    {"i": run_id, "p": self.project,
                     "s": json.dumps({"tests_passed": True, "build_database": {
                         "services": ["postgres"], "postgres": True, "mode": "auto",
                         "why": ["apps/api/package.json depends on pg"]}})})
                c.execute(self.text(
                    "UPDATE code_task_runs SET finalize_ctx = CAST(:f AS jsonb) WHERE id = :i"),
                    {"i": run_id, "f": json.dumps({"app_dir": "apps/api", "app_map": {
                        "root_path": "apps/api", "path": "/apps/api", "kind": "code"}})})
            # The build's own database is still alive when its preview starts (an auto-preview at
            # the end of the build), and the preview starts inside the build's scope.
            prep["build_db"] = build_services.provision(run_id).name
            with owned_process.owner_scope("code_run", run_id, project_id=self.project):
                started = preview_service.start_preview(self.engine, Settings(), run_id,
                                                        ready_timeout=300)
            prep["started"] = started
            with self.engine.begin() as c:
                prep["row"] = dict(c.execute(self.text(
                    "SELECT id, status, port, url, pid, command, error FROM app_previews "
                    "WHERE id = :i"), {"i": started["id"]}).mappings().one())
                prep["db_event"] = c.execute(self.text(
                    "SELECT data FROM events WHERE entity_id = :i AND event_type = "
                    "'app_preview.database_ready' ORDER BY created_at DESC LIMIT 1"),
                    {"i": started["id"]}).scalar()
            return started

        def serves() -> str:
            try:
                started = start()
            except CheckFailed:
                raise
            except Exception as exc:  # noqa: BLE001 — start_preview raises the preview's failure
                raise CheckFailed(f"the preview did not start: {type(exc).__name__}: {exc}") from exc
            need(started.get("status") == "running", f"the preview is {started.get('status')}: "
                 f"{str(started.get('error') or started)[:400]}")
            status, body = http(prep["row"]["url"] + "/")
            need(status == 200 and SEED_MARK in body,
                 f"/ answered {status} without the seeded catalogue: {body[:200]}")
            prep["served"] = True
            return f"/ lists {SEED_MARK!r} on port {prep['row']['port']}"

        row("preview: serves / with the seeded catalogue from the declared web app", serves)

        def own_database() -> str:
            if not prep.get("served"):
                raise NotReached("the preview never served the storefront")
            event = prep.get("db_event") or {}
            need(event.get("database") and event["database"] != prep["build_db"],
                 f"the preview has no database of its own (event {event}, build's "
                 f"{prep['build_db']})")
            build_services.teardown(run_id, reason="run_ended")
            time.sleep(2)
            status, body = http(prep["row"]["url"] + "/")
            need(status == 200 and SEED_MARK in body,
                 f"after the build's database was dropped / answered {status}: {body[:200]}")
            status, _ = http(prep["row"]["url"] + "/healthz")
            need(status == 200, f"after the build's database was dropped /healthz answered {status}")
            return f"its own database {event['database']} outlived the build's"

        row("preview: keeps serving when the build's database is dropped", own_database)

        def dead_api() -> str:
            if not prep.get("served"):
                raise NotReached("the preview never served the storefront")
            event = prep.get("db_event") or {}
            name = event.get("database")
            need(name, "the preview's database is unknown")
            # What BOSS did to Marquee's preview: its database ended under it. The API now
            # answers 503 for everything; the storefront still renders "unavailable" with a 200.
            import psycopg
            from psycopg import sql

            with psycopg.connect(os.environ["BOSS_BUILD_SERVICES_PG_URL"], autocommit=True) as conn:
                conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    sql.Identifier(name)))
            time.sleep(2)
            status, _ = http(prep["row"]["url"] + "/healthz")
            need(status >= 500, f"the app's own /healthz still says {status} with its API dead")
            preview_service._RESPAWN_ON_BOOT_LIMIT = 0   # judge the probe, not the respawn
            preview_service.reconcile_previews(self.engine, Settings())
            # The reaper's tick re-checks every running preview's declared services (G27).
            monitor = getattr(preview_service, "monitor_preview_health", None)
            if monitor is not None:
                monitor(self.engine)
            with self.engine.begin() as c:
                now = dict(c.execute(self.text("SELECT * FROM app_previews WHERE id = :i"),
                                     {"i": prep["row"]["id"]}).mappings().one())
            health = now.get("health") or {}
            if isinstance(health, str):
                health = json.loads(health or "{}")
            need(now["status"] != "running" or (health.get("state") not in (None, "ok")),
                 "BOSS still shows the preview running and healthy with its API dead")
            return (f"BOSS marked it {now['status']}, health {health.get('state')}: "
                    f"{'; '.join(health.get('reasons') or [])[:200] or now.get('error')}")

        row("preview: its health check catches a dead API", dead_api)
        self.stop_previews()
        with contextlib.suppress(Exception):
            build_services.teardown(run_id, reason="gate_end")
        shutil.rmtree(tree, ignore_errors=True)

    # -- 5. Playwright in the sandbox --------------------------------------------------------------
    def check_playwright(self) -> None:
        from boss_engine.services import owned_process, playwright_cache, workspace_perms

        version = json.loads((FIXTURE / "package.json").read_text())["devDependencies"][
            "@playwright/test"]

        def runs() -> str:
            shared = playwright_cache.browsers_dir()
            need(shared is not None, "no shared browser cache (toolchain cache volume) here")
            primed = playwright_cache.ensure(version)
            need(primed.get("ok"), f"BOSS could not cache chromium for {version}: "
                 f"{primed.get('detail')}")
            with self.sandbox("pw") as (_owner, ident):
                ws = ident.workspace("e2e")
                # BOSS's own way to seed a tree another uid runs (opened to the run's uid).
                workspace_perms.copy_tree(FIXTURE / "e2e", ws / "e2e")
                (ws / "package.json").write_text(json.dumps({
                    "name": "lumen-e2e", "private": True,
                    "devDependencies": {"@playwright/test": version}}, indent=2))
                env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                       "PLAYWRIGHT_BROWSERS_PATH": str(shared), "CI": "1"}

                def sh(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
                    return owned_process.run(argv, cwd=str(ws), env=env, capture_output=True,
                                             text=True, timeout=timeout)

                inst = sh(["npm", "install", "--no-audit", "--no-fund", "--loglevel=error"], 600)
                need(inst.returncode == 0, f"npm install as the sandbox uid failed: "
                     f"{(inst.stderr or inst.stdout)[-400:]}")
                pw = sh(["npx", "playwright", "install", "chromium"], 600)
                said = (pw.stdout or "") + (pw.stderr or "")
                need(pw.returncode == 0 and "EACCES" not in said,
                     f"playwright install failed in the sandbox (G24): {said[-400:]}")
                need("Downloading" not in said,
                     f"the sandbox downloaded a browser BOSS had cached: {said[-300:]}")
                test = sh(["npx", "playwright", "test", "--config", "e2e/playwright.config.mjs"],
                          600)
                said = (test.stdout or "") + (test.stderr or "")
                first = [ln.strip() for ln in said.splitlines()
                         if "EACCES" in ln or "Error" in ln or "error" in ln][:3]
                need(test.returncode == 0 and "1 passed" in said,
                     f"the Playwright suite did not pass in the sandbox: {' | '.join(first)} "
                     f"... {said[-300:]}")
            return (f"chromium for {version} from BOSS's cache "
                    f"({'cached' if primed.get('cached') else 'primed'}); suite: "
                    + " ".join(said.split())[-120:])

        row("playwright: installs and runs in the sandbox", runs)

    # -- 6. context overflow -----------------------------------------------------------------------
    def check_context(self) -> None:
        from boss_engine.config import get_settings
        from boss_engine.services import code_agent, stage_prompt_budget

        def compacted() -> str:
            d = self.work / "fake-claude"
            d.mkdir(parents=True, exist_ok=True)
            log = d / "calls.jsonl"
            fake = d / "claude"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                f"LOG = {str(log)!r}\n"
                "args = sys.argv[1:]\n"
                "if '-p' not in args:\n"
                "    print('2.1.0 (Claude Code)'); sys.exit(0)\n"
                "body = args[args.index('--') + 1] if '--' in args else sys.stdin.read()\n"
                "n = sum(1 for _ in open(LOG)) if os.path.exists(LOG) else 0\n"
                "open(LOG, 'a').write(json.dumps({'chars': len(body), 'resume': '--resume' in args})"
                " + '\\n')\n"
                "if n == 0:\n"
                "    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,"
                " 'result': 'Prompt is too long', 'session_id': 'sess-full'})); sys.exit(1)\n"
                "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
                " 'result': 'done: the stage finished on the compacted prompt',"
                " 'session_id': 'sess-ok', 'num_turns': 1,"
                " 'usage': {'input_tokens': 10, 'output_tokens': 5}}))\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
            os.environ["BOSS_CODE_AGENT_IDLE_TIMEOUT_SECONDS"] = "0"
            settings = get_settings().model_copy(update={"claude_cli_path": str(fake),
                                                         "claude_code_oauth_token": "test-only"})
            agent = code_agent.ClaudeCodeAgent(settings)
            tree = d / "tree"
            tree.mkdir(exist_ok=True)
            # A monorepo's carried context at the size that broke crun_d5cae457: every test path
            # of a large suite, the spec and the findings of earlier rounds.
            paths = [f"apps/{a}/test/area_{i % 40}/case_{i:05d}.test.mjs"
                     for i in range(6000) for a in ("api",)]
            prompt = ("=== TASK CONTEXT (shared verbatim across all pipeline stages) ===\n"
                      "TASK: Lumen Market store\n\nREFINED SPEC:\n" + ("The storefront lists the "
                      "catalogue from the API. " * 6000) + "\n\nFINDINGS:\n"
                      + "\n".join(f"- finding {i}: apps/web is missing" for i in range(2000))
                      + "\n\nFILES: " + ", ".join(paths)
                      + "\n\nYou are a software engineer. Do NOT commit. End with a summary.\n")
            need(len(prompt) > 2 * stage_prompt_budget.budget_chars(), "the prompt is not oversized")
            reply = agent.run_role(prompt, tree)
            calls = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
            need(len(calls) == 2, f"expected the full context then one compacted retry, saw "
                 f"{len(calls)} engine calls")
            need("compacted prompt" in str(reply.get("summary")), f"the stage failed: {reply}")
            limit = stage_prompt_budget.budget_chars(retry=True) + len(stage_prompt_budget.retry_note())
            need(calls[1]["chars"] <= limit + 50_000,
                 f"the retry was not compacted: {calls[1]['chars']} chars (budget {limit})")
            return (f"{len(prompt)} chars -> {calls[0]['chars']} then {calls[1]['chars']} after "
                    "'Prompt is too long'; the stage finished")

        row("context: an oversized stage prompt is compacted, not failed", compacted)

    # -- 7. hygiene --------------------------------------------------------------------------------
    def check_hygiene(self) -> None:
        from boss_engine.services import owned_process, sandbox_identity

        def nothing_left() -> str:
            self.stop_previews()
            for owner in list(self.released):
                with contextlib.suppress(Exception):
                    owned_process.terminate_owner(owner, reason="gate_end", grace=2.0)
                with contextlib.suppress(Exception):
                    sandbox_identity.release(owner)
            deadline = time.monotonic() + 15
            left: list[str] = []
            while time.monotonic() < deadline:
                left = sandbox_processes()
                if not left:
                    break
                time.sleep(1)
            orphans = owned_process.orphan_trees()
            need(not left, f"{len(left)} sandbox-uid process(es) still running: {left[:5]}")
            need(not orphans, f"orphaned owned process trees: {orphans}")
            return "no sandbox-uid process and no orphaned owned tree"

        row("hygiene: no orphan processes remain after the run", nothing_left)


GROUPS = ("sandbox", "build", "preview", "playwright", "context", "hygiene")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", action="append", default=[])
    args = ap.parse_args()
    only = {g.strip() for g in (args.only + (os.environ.get("BOSS_COMPLEX_APP_ONLY") or "")
                                .split(",")) if g.strip()}
    unknown = only - set(GROUPS)
    if unknown:
        print(f"unknown check group(s) {sorted(unknown)}; groups: {', '.join(GROUPS)}")
        return 2
    work = Path(tempfile.mkdtemp(prefix="boss-e2egate-complex-"))
    started = time.monotonic()
    gate = None
    try:
        gate = Gate(os.environ["BOSS_E2E_GATE_PG_URL"], work)
        for group in GROUPS:
            if only and group not in only and group != "hygiene":
                continue
            say(f"[gate] == {group} ({round(time.monotonic() - started)}s in)")
            getattr(gate, f"check_{'builds' if group == 'build' else group}")()
    except Exception as exc:  # noqa: BLE001
        RESULTS.append({"check": "gate set-up", "bug": "complex_app", "status": "FAIL",
                        "seconds": 0, "detail": f"{type(exc).__name__}: {exc}"[:500]})
        traceback.print_exc()
    finally:
        if gate is not None:
            with contextlib.suppress(Exception):
                gate.close()
        keep = Path(args.out).parent / "complex_app"
        with contextlib.suppress(Exception):
            keep.mkdir(parents=True, exist_ok=True)
            for f in work.glob("*.json"):
                (keep / f.name).write_text(f.read_text())
    Path(args.out).write_text(json.dumps({"results": RESULTS,
                                          "seconds": round(time.monotonic() - started, 1)},
                                         indent=1))
    return 1 if any(r["status"] not in ("PASS", "KNOWN-FAIL") for r in RESULTS) else 0


if __name__ == "__main__":
    sys.exit(main())
