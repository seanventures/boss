"""``python -m boss_engine.vigil.demo``: seed and inspect the Vigil demo fleet.

  setup      [--org ORG] [--weeks 5]   make the org's Operations project if it has none, then
                                     load the demo fleet into it (what POST /v1/vigil/demo-fleet
                                     does, run here instead of on the worker)
  load       --project P | --org ORG [--weeks 5] [--end EPOCH] [--regions a,b] [--services x,y]
  labels     --project P | --org ORG | --end EPOCH  [--out labels.json]
  dashboard  [--out dashboard.json]

``load`` writes through BOSS's metric floor write path into the database the engine is
configured for (DATABASE_URL); it prints counts, never the connection string.
"""
from __future__ import annotations

import argparse
import json
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m boss_engine.vigil.demo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("setup", help="make the Operations project and load the demo fleet")
    st.add_argument("--org", default="", help="the org (default: the only org there is)")
    st.add_argument("--weeks", type=int, default=5)
    ld = sub.add_parser("load", help="seed the demo fleet into a project's metric floor")
    ld.add_argument("--project", default="")
    ld.add_argument("--org", default="")
    ld.add_argument("--weeks", type=int, default=5)
    ld.add_argument("--end", type=int, default=None)
    ld.add_argument("--regions", default="")
    ld.add_argument("--services", default="")
    lb = sub.add_parser("labels", help="the injected-incident labels (for the replay harness)")
    lb.add_argument("--project", default="")
    lb.add_argument("--org", default="")
    lb.add_argument("--end", type=int, default=None)
    lb.add_argument("--out", default="")
    db = sub.add_parser("dashboard", help="the demo Grafana dashboard JSON")
    db.add_argument("--out", default="")
    a = ap.parse_args(argv)

    from . import load as L

    if a.cmd == "dashboard":
        text = json.dumps(L.demo_dashboard(), indent=2) + "\n"
        if a.out:
            open(a.out, "w").write(text)
        else:
            sys.stdout.write(text)
        return 0

    if a.cmd == "labels" and a.end is None and not (a.project or a.org):
        print("say which demo: --project P, --org ORG (its Operations project) or --end EPOCH",
              file=sys.stderr)
        return 2
    if a.cmd == "load" and not (a.project or a.org):
        print("say where to load: --project P or --org ORG (its Operations project)",
              file=sys.stderr)
        return 2
    engine = None
    if a.cmd in ("load", "setup") or (a.cmd == "labels" and a.end is None):
        from ...config import get_settings
        from ...db import get_engine

        settings = get_settings()
        engine = get_engine(settings)
    if a.cmd == "setup":
        from sqlalchemy import text as sql

        from .. import operations

        with engine.begin() as c:
            if not a.org:
                orgs = c.execute(sql("SELECT id FROM orgs ORDER BY id LIMIT 2")).scalars().all()
                if len(orgs) != 1:
                    print("this install has several orgs (or none): pass --org ORG",
                          file=sys.stderr)
                    return 2
                a.org = orgs[0]
            project = operations.ensure(c, settings, a.org, actor="vigil-demo")
        print(json.dumps({"project_id": project["project_id"], "created": project["created"]}),
              flush=True)
        a.project = project["project_id"]
        a.end, a.regions, a.services = None, "", ""
    elif a.cmd in ("load", "labels") and not a.project and a.org:
        from .. import operations

        with engine.begin() as c:
            found = operations.find(c, a.org)
        if found is None:
            print("that org has no Operations project yet: run `setup --org ORG` first",
                  file=sys.stderr)
            return 2
        a.project = found["project_id"]
    if a.cmd in ("load", "setup"):
        split = lambda s: tuple(x.strip() for x in s.split(",") if x.strip()) or None  # noqa: E731
        m = L.load_demo(engine, a.project, end=a.end, weeks=a.weeks, regions=split(a.regions),
                        services=split(a.services), progress=lambda s: print(s, flush=True))
        print(json.dumps({k: m[k] for k in ("project_id", "start", "end", "series", "points")}))
        return 0
    end = a.end if a.end is not None else L.loaded_end(engine, a.project)
    if end is None:
        print("no demo data is loaded for that project yet: load it first (setup or load), or "
              "pass --end", file=sys.stderr)
        return 2
    doc = L.export_labels(end, a.out or None)
    if not a.out:
        sys.stdout.write(json.dumps(doc, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
