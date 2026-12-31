#!/usr/bin/env python3
"""THE PHASE 0 EXIT GATE: a soak and the restart drills, against an INSTALLED BOSS, through its
real API, on the scripted engine (no model, no spend).

    python3 tests/soak/soak.py enable  [--install ~/boss] [--dry-run]
    python3 tests/soak/soak.py preflight
    python3 tests/soak/soak.py run --mode smoke|short|full [--concurrency 2] [--no-previews]
    python3 tests/soak/soak.py drill api-restart|lease-expiry|runner-kill|all
    python3 tests/soak/soak.py report artifacts/soak/<run>
    python3 tests/soak/soak.py disable [--install ~/boss] [--dry-run]

THE GATE (24 h, two concurrent builds + one preview cycled): no OOM kill, no API worker kill, no
lost or infra-failed build, no orphaned process, memory never `critical` by GET
/v1/system/resources; and each drill ends with its build finished without lost work.

Modes: `full` 24 h (the laptop gate), `short` 45 min (CI / nightly), `smoke` 20 min (the harness
proving itself). `--duration` overrides any of them.

THE INSTALL MUST RUN THE SCRIPTED ENGINE IN EVERY CONTAINER THAT CAN EXECUTE A BUILD OR AN AGENT
TURN (api, worker, build-runner, runner: soak_harness/overlay.py derives the list from the
install's compose file), with no model credential reachable there, or nothing is built: `run`
and `drill` refuse, and every build re-checks, rather than let a build reach a paid model. Turn
it on with `enable` and off with `disable` (after the install is upgraded, never during a gate:
both refuse while ~/boss-ops/heavy.lock is held or the build-runner has a build in it).

Auth (never on the command line): the install's local OWNER from the seeded test accounts, signed
in once and the session reused (soak_harness/api.py); or BOSS_SOAK_OWNER_CLIENT (your own owner
client module) or BOSS_SOAK_API_KEY. BOSS_SOAK_API (default http://localhost:8000),
BOSS_SOAK_PREFIX (the compose project, default boss-community) and BOSS_SOAK_INSTALL (default
~/boss) name the install.

Output, per run, in artifacts/soak/<UTC time>-<mode>/: timeline.jsonl (one row per sample, build,
preview and drill; flushed as written) and summary.md (rewritten every 10 minutes, and at the end).
Exit 0 on PASS, 1 on FAIL, 2 on INCONCLUSIVE or a refused start.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
REPO = HERE.parents[1]

from soak_harness import docker, gate, overlay  # noqa: E402
from soak_harness import guard as guard_mod  # noqa: E402
from soak_harness.api import Api, ApiDown  # noqa: E402
from soak_harness.driver import Driver, PreviewCycler  # noqa: E402
from soak_harness.drills import DRILLS, run_drill  # noqa: E402
from soak_harness.sampler import Sampler, now  # noqa: E402

ENABLE_HELP = """\
Enable the scripted engine (no model, no spend) on the install, after an upgrade and never while
a gate runs, with one command from any directory:
  python3 tests/soak/soak.py enable [--install ~/boss]
It recreates EVERY service that can run a build or an agent turn (api, worker, build-runner and
runner when it runs) with BOSS_SCRIPTED_ENGINE=1, the complex-retail fixture mounted read-only,
BOSS_PROVIDER_LOCK=scripted, every model credential blanked and the coding CLIs' homes masked,
and blanks the model gateway's keys (the overlay tests/soak/compose.scripted.yml, generated from
the install's compose file). Then:
  python3 tests/soak/soak.py preflight   (expect "ready": true)
To put the install back: python3 tests/soak/soak.py disable [--install ...]"""

MODES = {"smoke": 20 * 60, "short": 45 * 60, "full": 24 * 3600}


class Timeline:
    def __init__(self, run_dir: Path):
        run_dir.mkdir(parents=True, exist_ok=True)
        self.dir = run_dir
        self.path = run_dir / "timeline.jsonl"
        self._lock = threading.Lock()

    def __call__(self, row: dict[str, Any]) -> None:
        line = json.dumps(row, default=str, sort_keys=True)
        with self._lock, self.path.open("a") as f:
            f.write(line + "\n")
            f.flush()
        kind = row.get("kind")
        if kind in ("build", "preview", "drill", "harness"):
            brief = {k: row.get(k) for k in ("run_id", "preview_id", "drill", "class", "status",
                                               "phase", "seconds", "detail", "event") if row.get(k)}
            print(f"[soak] {row.get('at')} {kind}: {json.dumps(brief, default=str)[:300]}", flush=True)

    def summarize(self, title: str) -> dict[str, Any]:
        result = gate.judge(gate.load(self.path))
        (self.dir / "summary.md").write_text(gate.markdown(result, title))
        (self.dir / "summary.json").write_text(json.dumps(result, indent=2, default=str))
        return result


def _env() -> tuple[str, str]:
    return (os.environ.get("BOSS_SOAK_API") or "http://localhost:8000",
            os.environ.get("BOSS_SOAK_PREFIX") or "boss-community")


def _install() -> Path:
    return Path(os.environ.get("BOSS_SOAK_INSTALL") or overlay.DEFAULT_INSTALL).expanduser()


def _guard(prefix: str):
    plan = guard_mod.plan(_install())
    return lambda: guard_mod.check(prefix, plan)


def preflight(api: Api, prefix: str, guard: Any = None) -> dict[str, Any]:
    """What the install can do. Reads presence only: never a value of a credential."""
    guard = guard or _guard(prefix)
    out: dict[str, Any] = {"api_url": api.base_url, "auth": api.mode,
                           "principal": bool(api.principal), "health": api.healthy()}
    if api.auth_error and not api.principal:
        out["auth_error"] = api.auth_error
    try:
        status, body = api.get("/v1/system/resources")
        out["system_resources"] = status == 200 and isinstance(body, dict) and "level" in body
        if out["system_resources"]:
            out["memory_level"] = body.get("level")
    except ApiDown:
        out["system_resources"] = False
    out["containers"] = [n.removeprefix(prefix + "-") for n in docker.containers(prefix)]
    verdict = guard()
    out["build_executors"] = verdict["executors"]
    out["model_key_holders"] = verdict["key_holders"]
    out["scripted_everywhere"] = verdict["ok"]
    out["per_container"] = {
        c.removeprefix(prefix + "-"): {k: v for k, v in row.items() if k != "service"}
        for c, row in verdict["containers"].items()}
    out["safety_problems"] = verdict["problems"]
    need = ("health", "principal", "scripted_everywhere")
    missing = [k for k in need if not out[k]]
    out["ready"] = not missing
    out["paid_model"] = ("never: every build-executing container runs the scripted engine with no "
                         "model credential reachable, re-checked before each build, and builds ask "
                         "for model_config {default: scripted}")
    if missing:
        out["refusal"] = ("REFUSED, nothing will be built (a build here could reach a paid "
                          "model): " + ", ".join(missing) + " missing"
                          + (": " + "; ".join(verdict["problems"]) if verdict["problems"] else ""))
        if "scripted_everywhere" in missing:
            out["how_to_enable"] = ENABLE_HELP.splitlines()
    return out


def cmd_preflight(args: argparse.Namespace) -> int:
    url, prefix = _env()
    out = preflight(Api(url), prefix)
    print(json.dumps({k: v for k, v in out.items() if k != "how_to_enable"}, indent=2))
    if not out["ready"]:
        print("\n" + out["refusal"], file=sys.stderr)
        if out.get("how_to_enable"):
            print("\n" + ENABLE_HELP, file=sys.stderr)
        return 2
    return 0


def _run_dir(args: argparse.Namespace, label: str) -> Path:
    if args.out:
        return Path(args.out)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return REPO / "artifacts" / "soak" / f"{stamp}-{label}"


def cmd_run(args: argparse.Namespace) -> int:
    url, prefix = _env()
    duration = float(args.duration * 60 if args.duration else MODES[args.mode])
    api = Api(url)
    pre = preflight(api, prefix)
    tl = Timeline(_run_dir(args, args.mode))
    builds = not args.sample_only
    tl({"kind": "meta", "at": now(), "mode": args.mode, "duration_s": duration,
        "interval_s": args.interval, "concurrency": args.concurrency if builds else 0,
        "previews": builds and not args.no_previews, "api_url": url, "auth": api.mode,
        "prefix": prefix, "started_at": now(), "preflight": pre, "sample_only": not builds})
    print(f"[soak] run dir {tl.dir}", flush=True)
    if builds and not pre["ready"]:
        print(f"[soak] {pre.get('refusal')}", flush=True)
        if pre.get("how_to_enable"):
            print(ENABLE_HELP, flush=True)
        tl({"kind": "harness", "at": now(), "event": "refused", "detail": pre.get("refusal")})
        tl.summarize(f"BOSS soak ({args.mode})")
        return 2

    sampler = Sampler(api, prefix=prefix)
    t0 = time.monotonic()
    deadline = t0 + duration
    stop = threading.Event()
    threads: list[threading.Thread] = []
    driver = cycler = None
    if builds:
        def record(row: dict[str, Any]) -> None:
            tl(row)
            if cycler is not None and row.get("kind") == "build":
                cycler.note(row)        # a completed build is the next preview's source

        driver = Driver(api, record, prefix=prefix, project=args.project, concurrency=args.concurrency,
                        build_timeout=args.build_timeout * 60, guard=_guard(prefix))
        tl({"kind": "harness", "at": now(), "event": "project", **driver.ensure_project()})
        threads.append(threading.Thread(target=driver.loop, args=(deadline,), daemon=True))
        if not args.no_previews:
            cycler = PreviewCycler(api, driver, tl, hold=args.preview_hold)
            threads.append(threading.Thread(target=cycler.loop, args=(deadline,), daemon=True))
    for t in threads:
        t.start()
    last_summary = time.monotonic()
    try:
        while time.monotonic() < deadline or any(t.is_alive() for t in threads[:1]):
            tl(sampler.sample())
            if driver is not None and driver.aborted:
                print(f"[soak] stopping early: {driver.aborted}", flush=True)
                break
            if time.monotonic() - last_summary > 600:
                tl.summarize(f"BOSS soak ({args.mode}, in progress)")
                last_summary = time.monotonic()
            # After the deadline, keep sampling only while the last builds drain.
            if time.monotonic() >= deadline + args.drain * 60:
                break
            stop.wait(args.interval)
    except KeyboardInterrupt:
        print("[soak] interrupted", flush=True)
    finally:
        if driver:
            driver.stop.set()
            for run_id in list(driver.inflight):
                tl({"kind": "build", "at": now(), "run_id": run_id, "class": "lost",
                    "detail": "still running when the soak ended (drain window passed)"})
            driver.cancel_all()
        if cycler:
            cycler.stop.set()
        for t in threads:
            t.join(timeout=60)
        tl(sampler.sample())
        tl({"kind": "end", "at": now(), "elapsed_s": round(time.monotonic() - t0, 1)})
    result = tl.summarize(f"BOSS soak ({args.mode})")
    print((tl.dir / "summary.md").read_text(), flush=True)
    return {"PASS": 0, "FAIL": 1}.get(result["verdict"], 2)


def cmd_drill(args: argparse.Namespace) -> int:
    url, prefix = _env()
    api = Api(url)
    pre = preflight(api, prefix)
    tl = Timeline(_run_dir(args, f"drill-{args.name}"))
    tl({"kind": "meta", "at": now(), "mode": f"drill-{args.name}", "api_url": url,
        "auth": api.mode, "prefix": prefix, "started_at": now(), "preflight": pre})
    if not pre["ready"]:
        print(f"[soak] {pre.get('refusal')}", flush=True)
        if pre.get("how_to_enable"):
            print(ENABLE_HELP, flush=True)
        tl({"kind": "harness", "at": now(), "event": "refused", "detail": pre.get("refusal")})
        tl.summarize("BOSS restart drills")
        return 2
    driver = Driver(api, tl, prefix=prefix, project=args.project, concurrency=1,
                    guard=_guard(prefix))
    tl({"kind": "harness", "at": now(), "event": "project", **driver.ensure_project()})
    sampler = Sampler(api, prefix=prefix)
    tl(sampler.sample())
    names = list(DRILLS) if args.name == "all" else [args.name]
    for name in names:
        run_drill(name, driver, tl, prefix=prefix, pause=args.pause, target=args.target,
                  finish_timeout=args.build_timeout * 60)
        tl(sampler.sample())
    result = tl.summarize("BOSS restart drills")
    print((tl.dir / "summary.md").read_text(), flush=True)
    return {"PASS": 0, "FAIL": 1}.get(result["verdict"], 2)


#: What the docker CLI needs from this shell; everything else comes from the install's .env, so a
#: key exported in the operator's shell never reaches a container through interpolation.
_SHELL_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "SHELL")


def compose_env(install: Path, project: str, fixture: Optional[Path]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _SHELL_KEEP or k.startswith("DOCKER_")}
    tag = overlay.env_values(install / ".env", ["BOSS_COMMUNITY_IMAGE_TAG"]).get("BOSS_COMMUNITY_IMAGE_TAG")
    env.update({"COMPOSE_PROJECT_NAME": project, "BOSS_COMMUNITY_IMAGE_TAG": tag or project})
    if fixture is not None:
        env["BOSS_SOAK_FIXTURE"] = str(fixture)
    return env


def runner_idle(container: str) -> Optional[bool]:
    """Is the build-runner empty? (apps.api.build_runner status --idle, as build_runner.sh asks.)"""
    try:
        done = subprocess.run(["docker", "exec", container, "python", "-m",
                               "apps.api.build_runner", "status", "--idle"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.returncode == 0


def wait_healthy(containers: list[str], timeout: float = 300.0) -> list[str]:
    """The containers not running (or not healthy, when they have a check) by the deadline."""
    deadline = time.monotonic() + timeout
    while True:
        rows = docker.inspect(containers)
        bad = [c for c in containers
               if (rows.get(c) or {}).get("status") != "running"
               or (rows.get(c) or {}).get("health") not in (None, "healthy")]
        if not bad or time.monotonic() > deadline:
            return bad
        time.sleep(5)


def toggle(on: bool, install: Path, *, project: Optional[str] = None, fixture: Optional[Path] = None,
           dry_run: bool = False, out: Any = print, wait: float = 300.0) -> int:
    """Apply (on) or remove the scripted-engine overlay on an install. Prints every step."""
    verb = "enable" if on else "disable"
    install = Path(install).expanduser().resolve()
    compose_file, env_file = overlay.install_compose(install), install / ".env"
    for f in (compose_file, env_file):
        if not f.is_file():
            out(f"[soak {verb}] REFUSED: {f} not found (is {install} a BOSS install? --install)")
            return 2
    held = overlay.heavy_lock_holder()
    if held:
        out(f"[soak {verb}] REFUSED: a heavy run holds {held}; wait for it to clear "
            "(never recreate containers during a gate)")
        return 2
    project = (project or overlay.env_values(env_file, ["COMPOSE_PROJECT_NAME"]).get("COMPOSE_PROJECT_NAME")
               or "boss-community")
    doc = overlay.load(compose_file)
    cls = overlay.classify(doc)
    running = docker.services(project)
    # api and worker always; a profile service (build-runner, runner) only when the install runs it.
    targets = [s for s in cls["executors"] + cls["key_holders"]
               if s in running or s in guard_mod.REQUIRED]
    out(f"[soak {verb}] install {install}, compose project {project}")
    out(f"[soak {verb}] build-executing services (from {compose_file}): {', '.join(cls['executors'])}")
    out(f"[soak {verb}] model-key holders: {', '.join(cls['key_holders']) or 'none'}")
    out(f"[soak {verb}] recreating: {', '.join(targets)}"
        + (f" (not running, left alone: {', '.join(s for s in cls['executors'] if s not in targets)})"
           if any(s not in targets for s in cls["executors"]) else ""))
    if "build-runner" in targets:
        for c in running.get("build-runner", []):
            idle = runner_idle(c)
            if idle is not True:
                out(f"[soak {verb}] REFUSED: {c} has a build in it (or did not answer); recreating "
                    "it now would end that build. Let it finish or cancel it, then run this again.")
                return 2
    overlay_path: Optional[Path] = None
    if on:
        fixture = Path(fixture or REPO / "tests" / "e2e" / "fixtures" / "complex-retail").resolve()
        if not (fixture / "store").is_dir() or not (fixture / "design.txt").is_file():
            out(f"[soak {verb}] REFUSED: {fixture} is not the complex-retail fixture (store/, design.txt)")
            return 2
        # Beside the install's other generated overlays (compose_files.sh writes .boss/*.yml); a
        # dry run writes nowhere in the install.
        where = Path(tempfile.mkdtemp(prefix="boss-soak-")) if dry_run else install / ".boss"
        overlay_path = where / "soak-scripted.compose.yml"
        overlay_path.parent.mkdir(parents=True, exist_ok=True)
        src = install if (install / "Dockerfile.community").is_file() else overlay.ROOT
        overlay_path.write_text(overlay.generate(doc, src))
        gaps = overlay.covered(doc, overlay.load(overlay_path), src)
        if gaps:
            out(f"[soak {verb}] REFUSED: the overlay misses {'; '.join(gaps)}")
            return 2
        out(f"[soak {verb}] overlay {overlay_path} (generated from the install's compose file), "
            f"fixture {fixture} read-only")
    try:
        files = overlay.install_files(install, env_file)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        out(f"[soak {verb}] REFUSED: {exc}")
        return 2
    base = overlay.compose_base(install, project, files, env_file, overlay_path)
    profiles = overlay.profiles_of(doc, targets)
    env = compose_env(install, project, fixture if on else None)
    cmd = overlay.up_command(base, targets, profiles)
    rm = overlay.rm_command(base, targets, profiles)
    # Compose's merged config, read in-process and never printed (it holds the .env's values).
    done = subprocess.run(overlay.config_command(base, profiles), env=env, capture_output=True,
                          text=True, timeout=120)
    if done.returncode != 0:
        out(f"[soak {verb}] FAILED: compose config is INVALID: {(done.stderr or '').strip()[-400:]}")
        return 1
    if on:
        # Every credential location of every executor must come out as the read-only tmpfs.
        try:
            merged = json.loads(done.stdout)
        except json.JSONDecodeError:
            out(f"[soak {verb}] FAILED: compose config did not answer JSON")
            return 1
        gaps = overlay.mask_problems(merged, doc, [s for s in targets if s in cls["executors"]], src)
        if gaps:
            out(f"[soak {verb}] REFUSED: compose's merged config does not mask: {'; '.join(gaps)}")
            return 2
        out(f"[soak {verb}] compose config: every credential location is a read-only tmpfs")
    out(f"[soak {verb}] first {' '.join(rm)}")
    out(f"[soak {verb}] then  {' '.join(cmd)}")
    if dry_run:
        out(f"[soak {verb}] dry run: compose config valid; nothing was changed")
        return 0
    # Remove, then create: a recreated container keeps its old volume mounts (overlay.rm_command).
    done = subprocess.run(rm, env=env, stdin=subprocess.DEVNULL, timeout=300)
    if done.returncode != 0:
        out(f"[soak {verb}] FAILED: docker compose rm exited {done.returncode}")
        return 1
    done = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, timeout=900)
    if done.returncode != 0:
        out(f"[soak {verb}] FAILED: docker compose up exited {done.returncode}")
        return 1
    now_running = docker.services(project)
    containers = [c for s in targets for c in now_running.get(s, [])]
    bad = wait_healthy(containers, wait)
    if bad:
        out(f"[soak {verb}] FAILED: not healthy after {wait:.0f}s: {', '.join(bad)}")
        return 1
    plan = guard_mod.plan(install)
    if on:
        verdict = guard_mod.check(project, plan)
        if not verdict["ok"]:
            out(f"[soak {verb}] FAILED the safety check: {'; '.join(verdict['problems'])}")
            return 1
        out(f"[soak {verb}] done: {', '.join(containers)} run the scripted engine, no model "
            "credential reachable. Next: python3 tests/soak/soak.py preflight")
        return 0
    still = [c for s in cls["executors"] for c in now_running.get(s, [])
             if docker.scripted_status(c)["engine"]]
    if still:
        out(f"[soak {verb}] FAILED: still on the scripted engine: {', '.join(still)}")
        return 1
    out(f"[soak {verb}] done: {', '.join(containers)} recreated on the install's own configuration")
    return 0


def cmd_toggle(args: argparse.Namespace) -> int:
    return toggle(args.cmd == "enable", Path(args.install), project=args.project_name,
                  fixture=Path(args.fixture) if getattr(args, "fixture", None) else None,
                  dry_run=args.dry_run, wait=args.wait)


def cmd_report(args: argparse.Namespace) -> int:
    tl = Timeline(Path(args.run_dir))
    result = tl.summarize(args.title)
    print((tl.dir / "summary.md").read_text())
    return {"PASS": 0, "FAIL": 1}.get(result["verdict"], 2)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("preflight").set_defaults(fn=cmd_preflight)
    for name in ("enable", "disable"):
        t = sub.add_parser(name, help=f"{name} the scripted-engine overlay on an install")
        t.add_argument("--install", default=str(_install()),
                       help="the install directory (default $BOSS_SOAK_INSTALL or ~/boss)")
        t.add_argument("--project-name", default=None,
                       help="compose project (default COMPOSE_PROJECT_NAME in .env, else boss-community)")
        if name == "enable":
            t.add_argument("--fixture", default=None,
                           help="default: tests/e2e/fixtures/complex-retail in this checkout")
        t.add_argument("--dry-run", action="store_true",
                       help="print the plan and validate the compose config; change nothing")
        t.add_argument("--wait", type=float, default=300.0, help="seconds to wait for health")
        t.set_defaults(fn=cmd_toggle)

    r = sub.add_parser("run")
    r.add_argument("--mode", choices=sorted(MODES), default="short")
    r.add_argument("--duration", type=float, help="minutes (overrides the mode)")
    r.add_argument("--concurrency", type=int, default=2)
    r.add_argument("--interval", type=float, default=60.0, help="seconds between samples")
    r.add_argument("--no-previews", action="store_true")
    r.add_argument("--preview-hold", type=float, default=120.0, help="seconds a preview serves")
    r.add_argument("--build-timeout", type=float, default=45.0, help="minutes one build may take")
    r.add_argument("--drain", type=float, default=30.0,
                   help="minutes past the window to let in-flight builds finish")
    r.add_argument("--sample-only", action="store_true",
                   help="measure the install without starting builds (an idle baseline)")
    r.add_argument("--project", default="soak-harness")
    r.add_argument("--out")
    r.set_defaults(fn=cmd_run)

    d = sub.add_parser("drill")
    d.add_argument("name", choices=sorted(DRILLS) + ["all"])
    d.add_argument("--pause", type=float, default=360.0, help="lease-expiry: seconds frozen")
    d.add_argument("--target", choices=["api-worker", "worker"], default="api-worker",
                   help="runner-kill: what is SIGKILLed")
    d.add_argument("--build-timeout", type=float, default=60.0)
    d.add_argument("--project", default="soak-harness")
    d.add_argument("--out")
    d.set_defaults(fn=cmd_drill)

    rep = sub.add_parser("report")
    rep.add_argument("run_dir")
    rep.add_argument("--title", default="BOSS Phase 0 soak")
    rep.set_defaults(fn=cmd_report)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
