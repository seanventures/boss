"""NO SOAK BUILD MAY REACH A PAID MODEL: the check run by `preflight` and before EVERY build.

Inside every running container of every service that can execute a build or an agent turn
(overlay.classify: api, worker, build-runner, runner, and whatever the compose file adds), the
scripted engine must be on with its fixture and plan mounted, the provider lock must be
`scripted`, and no model credential may be reachable: no provider key or CLI token set, no CLI
login file present. Every other holder of a model key (the model gateway) must have none set.
api and worker must be running; a stopped executor runs nothing and is skipped.

Reads presence only (docker.model_access): never a value.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from . import docker, overlay

REQUIRED = ("api", "worker")
REPO_COMPOSE = Path(__file__).resolve().parents[3] / "scripts" / "install" / "community-compose.yml"


def plan(install: Optional[Path]) -> dict[str, Any]:
    """The classes, from the INSTALL's compose file when there is one (it may be newer or older
    than this checkout), else this checkout's."""
    path = overlay.install_compose(install) if install else None
    if not (path and path.is_file()):
        path = REPO_COMPOSE
    doc = overlay.load(path)
    cls = overlay.classify(doc)
    names = sorted({k for keys in cls["model_env"].values() for k in keys} | overlay.MODEL_ENV_EXTRA)
    root = Path(install) if install and (Path(install) / "Dockerfile.community").is_file() else overlay.ROOT
    return {**cls, "compose": str(path), "names": names, "root": str(root),
            "services": {s: doc["services"][s] or {} for s in cls["executors"]}}


def check(project: str, p: dict[str, Any]) -> dict[str, Any]:
    running = docker.services(project)
    problems: list[str] = []
    rows: dict[str, Any] = {}
    logins = list(overlay.LOGIN_FILES)
    root = Path(p.get("root") or overlay.ROOT)
    for svc in REQUIRED:
        if not running.get(svc):
            problems.append(f"{svc}: not running")
    for svc in p["executors"]:
        for c in running.get(svc, []):
            st = docker.scripted_status(c)
            svc_def = (p.get("services") or {}).get(svc) or {}
            if p.get("services"):
                live = docker.mounts(c)
                if live is None:
                    problems.append(f"{c}: its mounts could not be read")
                else:
                    doc = {"services": {svc: svc_def}}
                    problems += [f"{c}: " + m.split(": ", 1)[1] for m in
                                 overlay.mask_problems({}, doc, [svc], root, live={svc: live})]
            acc = docker.model_access(c, p["names"], [overlay.user_home(svc_def, root)], logins)
            rows[c] = {"service": svc, "scripted_engine": st["engine"],
                       "fixture": st["fixture"], "design": st["design"], "model_access": acc}
            for k, label in (("engine", "BOSS_SCRIPTED_ENGINE"), ("fixture", "the fixture"),
                             ("design", "the design plan")):
                if not st[k]:
                    problems.append(f"{c}: {label} missing")
            if acc is None:
                problems.append(f"{c}: could not be read")
                continue
            if acc["provider_lock"] != "scripted":
                problems.append(f"{c}: provider lock is {acc['provider_lock'] or 'unset'}, not scripted")
            if not acc.get("logins_paused"):
                problems.append(f"{c}: BOSS_SOAK_PAUSE_CLI_LOGINS is not 1 (the keep-alive would "
                                "mark the operator's real login lost)")
            if acc["env"]:
                problems.append(f"{c}: model credential set: {', '.join(acc['env'])}")
            if acc["logins"]:
                problems.append(f"{c}: CLI login present: {', '.join(acc['logins'])}")
    for svc in p["key_holders"]:
        for c in running.get(svc, []):
            acc = docker.model_access(c, p["model_env"].get(svc, []), [], [])
            rows[c] = {"service": svc, "model_access": acc}
            if acc is None:
                problems.append(f"{c}: could not be read")
            elif acc["env"]:
                problems.append(f"{c}: model credential set: {', '.join(acc['env'])}")
    return {"ok": not problems, "problems": problems, "containers": rows,
            "executors": p["executors"], "key_holders": p["key_holders"]}
