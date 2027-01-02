#!/usr/bin/env python3
"""The reference deployments' generated files, from the two sources of truth (Phase 6).

    python3 deploy/gen_reference.py          # write them
    python3 deploy/gen_reference.py --check  # exit 1 and name each file that drifted (CI)

Sources:
  * engine/boss_engine/services/host_sizing.py: the 8, 16 and 32 GB profiles the installer sizes
    every container from (#644). The single-VM sizing table, the Helm chart's
    values-size-{8,16,32}gb.yaml and the chart's default component memory all come from it, so a
    profile change that is not carried here fails CI.
  * scripts/install/community-compose.yml: the services and images a single-VM install runs. The
    air-gapped image list (deploy/airgap/images.txt) is every image it names.

Generated:
  deploy/helm/boss/values-size-8gb.yaml, values-size-16gb.yaml, values-size-32gb.yaml
  deploy/airgap/images.txt
  docs/deploy/SINGLE_VM.md, between the `sizing:begin` / `sizing:end` markers

Kubernetes has no single "API envelope" the way the compose api container is: builds run in the
build-runner pod. The API's share of a profile is therefore split: the api pod gets the control
plane's floor (API_RUN_MIN_MB, a worker process and a preview), the build runner the rest, so the
caps still sum to the profile less its headroom. Requests are a quarter of each cap (half for
Postgres): the profile schedules on one node of its size and the caps stay ceilings, as in compose.
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SIZING_PY = ROOT / "engine/boss_engine/services/host_sizing.py"
COMPOSE = ROOT / "scripts/install/community-compose.yml"
CHART = ROOT / "deploy/helm/boss"
IMAGES_TXT = ROOT / "deploy/airgap/images.txt"
SINGLE_VM_MD = ROOT / "docs/deploy/SINGLE_VM.md"
PROFILE_MB = {"8": 8 * 1024, "16": 16 * 1024, "32": 32 * 1024}
#: The tag the installer gives BOSS's own images (BOSS_COMMUNITY_IMAGE_TAG's default). In
#: images.txt it is written {tag}: export-images.sh substitutes the tag being exported.
LOCAL_TAG = "boss-community"


def load_sizing():
    spec = importlib.util.spec_from_file_location("host_sizing", SIZING_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["host_sizing"] = module
    spec.loader.exec_module(module)
    return module


def _request(limit: int, share: float = 0.25) -> int:
    return max(32, int(limit * share))


def _mem(limit: int, share: float = 0.25) -> dict:
    return {"requests": {"memory": f"{_request(limit, share)}Mi"}, "limits": {"memory": f"{limit}Mi"}}


def chart_memory(profile: str) -> dict[str, dict]:
    """Chart path -> {requests, limits} memory for one profile."""
    sizing = load_sizing()
    plan = sizing.plan(PROFILE_MB[profile], dev=False, monitoring=True)
    caps = dict(plan.limits_mb)
    api_total = caps["api"]
    api = sizing.API_RUN_MIN_MB
    runner = max(0, api_total - api)
    out = {
        "api": _mem(api),
        "worker": _mem(caps["worker"]),
        "postgres": _mem(caps["db"], 0.5),
        "components.buildRunner": _mem(runner),
        "components.buildServices": _mem(caps["build-services"]),
        "components.egress": _mem(caps["egress"]),
        "components.modelGateway": _mem(caps["model-gateway"]),
        "components.mcpTools": _mem(caps["mcp-tools"]),
        "components.kgMcp": _mem(caps["kg-mcp"]),
        "components.web": _mem(caps["web"]),
        "components.dbTest": _mem(caps["db-test"]),
        "components.prometheus": _mem(sizing.MONITORING_MB["prometheus"]),
        "components.grafana": _mem(sizing.MONITORING_MB["grafana"]),
    }
    return out


#: The subchart's value for each Postgres setting (charts/postgres/values.yaml).
CHART_PG = {"shared_buffers": "sharedBuffers", "effective_cache_size": "effectiveCacheSize",
            "work_mem": "workMem", "maintenance_work_mem": "maintenanceWorkMem",
            "max_connections": "maxConnections"}


def chart_postgres(profile: str) -> dict:
    """The Postgres subchart's settings for one profile (host_sizing.postgres_settings, the
    same numbers compose's `db` gets from .env)."""
    plan = load_sizing().plan(PROFILE_MB[profile], dev=False, monitoring=True)
    return {CHART_PG[name]: (int(value) if name == "max_connections" else value)
            for name, value in plan.postgres.items()}


def size_values(profile: str) -> str:
    sizing = load_sizing()
    plan = sizing.plan(PROFILE_MB[profile], dev=False, monitoring=True)
    values: dict = {
        "api": {"replicaCount": 1},
        "worker": {"replicaCount": 1},
        "autoscaling": {"api": {"enabled": False}, "worker": {"enabled": False}},
        "pdb": {"api": {"enabled": False}, "worker": {"enabled": False}},
        "components": {},
    }
    for path, resources in chart_memory(profile).items():
        node = values
        for part in path.split("."):
            node = node.setdefault(part, {})
        node["resources"] = resources
    values["postgres"].update(chart_postgres(profile))
    header = (
        f"# GENERATED by deploy/gen_reference.py from engine/boss_engine/services/host_sizing.py:\n"
        f"# the {profile} GB profile (#644) on ONE node of that size. Do not edit; run the generator.\n"
        f"#\n"
        f"#   helm upgrade --install boss ./deploy/helm/boss -f ./deploy/helm/boss/values-size-{profile}gb.yaml\n"
        f"#\n"
        f"# Verdict for {profile} GB of Docker memory: {plan.verdict()}\n"
        f"# The compose api's share ({plan.api_mb} MB) is split: api {sizing.API_RUN_MIN_MB} MB (control\n"
        f"# plane + previews), build-runner {max(0, plan.api_mb - sizing.API_RUN_MIN_MB)} MB (builds). "
        f"Memory requests are a quarter\n"
        f"# of each cap (half for Postgres); the caps are the limits. CPU keeps values.yaml's.\n"
        f"# One replica each: the HA profile is values-ha.yaml (several nodes).\n"
    )
    return header + yaml.safe_dump(values, sort_keys=True, default_flow_style=False)


def sizing_table() -> str:
    sizing = load_sizing()
    rows = ["db", "worker", "build-services", "egress", "model-gateway", "mcp-tools", "kg-mcp", "web",
            "prometheus", "grafana"]
    plans = {p: sizing.plan(PROFILE_MB[p], dev=False, monitoring=True) for p in PROFILE_MB}
    lines = ["| Container | 8 GB | 16 GB | 32 GB |", "|---|---:|---:|---:|"]
    for name in rows:
        cells = []
        for p in PROFILE_MB:
            value = plans[p].counted.get(name, plans[p].limits_mb.get(name, 0))
            cells.append(f"{value} MB")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    lines.append("| api (and the builds it runs) | " + " | ".join(
        f"{plans[p].api_mb} MB" for p in PROFILE_MB) + " |")
    lines.append("| headroom (kernel, Docker, page cache) | " + " | ".join(
        f"{plans[p].headroom_mb} MB" for p in PROFILE_MB) + " |")
    lines.append("| Postgres shared_buffers / work_mem / max_connections | " + " | ".join(
        f"{plans[p].postgres['shared_buffers']} / {plans[p].postgres['work_mem']} / "
        f"{plans[p].postgres['max_connections']}" for p in PROFILE_MB) + " |")
    lines.append("| **can build with agents?** | " + " | ".join(
        ("yes" if plans[p].fits_builds else "run packs and apps only" if plans[p].fits_run else "too small")
        for p in PROFILE_MB) + " |")
    return "\n".join(lines) + "\n"


_DEFAULT = re.compile(r"\$\{[A-Z0-9_]+:-((?:[^${}]|\$\{[^{}]*\})*)\}")


def _resolve(image: str) -> str:
    """A compose image string with every ${VAR:-default} replaced by its default."""
    previous = None
    while previous != image:
        previous = image
        image = _DEFAULT.sub(lambda m: m.group(1), image)
    return image


def images_list() -> str:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    found: dict[str, list[str]] = {}
    for name, service in compose["services"].items():
        image = _resolve(str(service.get("image") or ""))
        if not image:
            continue
        repo, _, tag = image.rpartition(":")
        if tag == LOCAL_TAG:
            image = f"{repo}:{{tag}}"
        found.setdefault(image, []).append(name)
    lines = [
        "# GENERATED by deploy/gen_reference.py from scripts/install/community-compose.yml. Do not edit.",
        "# Every image a BOSS install can run, one per line, then the compose services that use it.",
        "# {tag} is the tag of BOSS's own images (the installer's default: boss-community);",
        "# deploy/airgap/export-images.sh substitutes it.",
    ]
    for image in sorted(found):
        lines.append(f"{image}  # {' '.join(sorted(found[image]))}")
    return "\n".join(lines) + "\n"


def _splice(text: str, block: str) -> str:
    begin, end = "<!-- sizing:begin (generated by deploy/gen_reference.py) -->", "<!-- sizing:end -->"
    if begin not in text or end not in text:
        raise SystemExit(f"{SINGLE_VM_MD}: the sizing markers are missing")
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    return f"{head}{begin}\n{block}{end}{tail}"


def outputs() -> dict[Path, str]:
    out = {CHART / f"values-size-{p}gb.yaml": size_values(p) for p in PROFILE_MB}
    out[IMAGES_TXT] = images_list()
    out[SINGLE_VM_MD] = _splice(SINGLE_VM_MD.read_text(encoding="utf-8"), sizing_table())
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--check", action="store_true", help="fail when a generated file drifted")
    args = parser.parse_args(argv)
    drifted = []
    for path, content in outputs().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == content:
            continue
        if args.check:
            drifted.append(str(path.relative_to(ROOT)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
    if drifted:
        print("Out of date (run: python3 deploy/gen_reference.py): " + ", ".join(drifted), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
