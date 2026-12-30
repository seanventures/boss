#!/usr/bin/env python3
"""THE PHASE 0 EXIT GATE: a soak and the restart drills, against an INSTALLED BOSS, through its
real API, on the scripted engine (no model, no spend).

    python3 tests/soak/soak.py preflight
    python3 tests/soak/soak.py run --mode smoke|short|full [--concurrency 2] [--no-previews]
    python3 tests/soak/soak.py drill api-restart|lease-expiry|runner-kill|all
    python3 tests/soak/soak.py report artifacts/soak/<run>

THE GATE (24 h, two concurrent builds + one preview cycled): no OOM kill, no API worker kill, no
lost or infra-failed build, no orphaned process, memory never `critical` by GET
/v1/system/resources; and each drill ends with its build finished without lost work.

Modes: `full` 24 h (the laptop gate), `short` 45 min (CI / nightly), `smoke` 20 min (the harness
proving itself). `--duration` overrides any of them.

THE INSTALL MUST RUN THE SCRIPTED ENGINE, or nothing is built: `run` and `drill` refuse rather
than let a build reach a paid model. Turn it on for a soak with the override next to this file
(after the install is upgraded, never during a gate):

    BOSS_SOAK_FIXTURE=$PWD/tests/e2e/fixtures/complex-retail \\
      docker compose -f <install>/scripts/install/community-compose.yml \\
                     -f tests/soak/compose.scripted.yml up -d api worker

Auth (never on the command line): BOSS_SOAK_OWNER_CLIENT (a local-owner session client, signed in
once per process) or BOSS_SOAK_API_KEY. BOSS_SOAK_API (default http://localhost:8000) and
BOSS_SOAK_PREFIX (default boss-community) name the install.

Output, per run, in artifacts/soak/<UTC time>-<mode>/: timeline.jsonl (one row per sample, build,
preview and drill; flushed as written) and summary.md (rewritten every 10 minutes, and at the end).
Exit 0 on PASS, 1 on FAIL, 2 on INCONCLUSIVE or a refused start.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
REPO = HERE.parents[1]

from soak_harness import docker, gate  # noqa: E402
from soak_harness.api import Api, ApiDown  # noqa: E402
from soak_harness.driver import Driver, PreviewCycler  # noqa: E402
from soak_harness.drills import DRILLS, run_drill  # noqa: E402
from soak_harness.sampler import Sampler, now  # noqa: E402

ENABLE_HELP = """\
Enable the scripted engine (no model, no spend) on the install, after an upgrade and never while
a gate runs:
  1. env BOSS_SCRIPTED_ENGINE=1 on the api and worker, with BOSS_SCRIPTED_FIXTURE and
     BOSS_SCRIPTED_DESIGN naming the complex-retail fixture: the overlay
     tests/soak/compose.scripted.yml sets all three and mounts the fixture read-only.
  2. from this checkout:
       BOSS_SOAK_FIXTURE=$PWD/tests/e2e/fixtures/complex-retail \\
         docker compose -f <install>/scripts/install/community-compose.yml \\
                        -f tests/soak/compose.scripted.yml up -d api worker
  3. python3 tests/soak/soak.py preflight   (expect "ready": true)
  To put the install back: the same compose command without the second -f."""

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


def preflight(api: Api, prefix: str) -> dict[str, Any]:
    """What the install can do. Reads presence only: never a value of a credential."""
    api_c = f"{prefix}-api-1"
    out: dict[str, Any] = {"api_url": api.base_url, "auth": api.mode,
                           "principal": bool(api.principal), "health": api.healthy()}
    try:
        status, body = api.get("/v1/system/resources")
        out["system_resources"] = status == 200 and isinstance(body, dict) and "level" in body
        if out["system_resources"]:
            out["memory_level"] = body.get("level")
    except ApiDown:
        out["system_resources"] = False
    out["containers"] = [n.removeprefix(prefix + "-") for n in docker.containers(prefix)]
    api_s = docker.scripted_status(api_c)
    worker_s = docker.scripted_status(f"{prefix}-worker-1")
    out["scripted_engine"] = api_s["engine"]
    out["scripted_fixture"] = api_s["fixture"]
    out["scripted_design"] = api_s["design"]
    out["worker_scripted_engine"] = worker_s["engine"]
    need = ("health", "principal", "scripted_engine", "scripted_fixture", "scripted_design")
    missing = [k for k in need if not out[k]]
    out["ready"] = not missing
    out["paid_model"] = "never: builds ask for model_config {default: scripted} and are refused " \
                        "unless the api container runs the scripted engine"
    if missing:
        out["refusal"] = ("REFUSED, nothing will be built (a build here could reach a paid "
                          "model): " + ", ".join(missing) + " missing")
        if any(k.startswith("scripted") for k in missing):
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
                        build_timeout=args.build_timeout * 60)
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
    driver = Driver(api, tl, prefix=prefix, project=args.project, concurrency=1)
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


def cmd_report(args: argparse.Namespace) -> int:
    tl = Timeline(Path(args.run_dir))
    result = tl.summarize(args.title)
    print((tl.dir / "summary.md").read_text())
    return {"PASS": 0, "FAIL": 1}.get(result["verdict"], 2)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("preflight").set_defaults(fn=cmd_preflight)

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
