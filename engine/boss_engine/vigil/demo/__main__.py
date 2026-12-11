"""``python -m boss_engine.vigil.demo``: seed and inspect the Vigil demo fleet.

  load       --project P [--weeks 5] [--end EPOCH] [--regions a,b] [--services x,y]
  labels     --project P | --end EPOCH  [--out labels.json]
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
    ld = sub.add_parser("load", help="seed the demo fleet into a project's metric floor")
    ld.add_argument("--project", required=True)
    ld.add_argument("--weeks", type=int, default=5)
    ld.add_argument("--end", type=int, default=None)
    ld.add_argument("--regions", default="")
    ld.add_argument("--services", default="")
    lb = sub.add_parser("labels", help="the injected-incident labels (for the replay harness)")
    lb.add_argument("--project", default="")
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

    engine = None
    if a.cmd == "load" or (a.cmd == "labels" and a.project and a.end is None):
        from ...config import get_settings
        from ...db import get_engine

        engine = get_engine(get_settings())
    if a.cmd == "load":
        split = lambda s: tuple(x.strip() for x in s.split(",") if x.strip()) or None  # noqa: E731
        m = L.load_demo(engine, a.project, end=a.end, weeks=a.weeks, regions=split(a.regions),
                        services=split(a.services), progress=lambda s: print(s, flush=True))
        print(json.dumps({k: m[k] for k in ("project_id", "start", "end", "series", "points")}))
        return 0
    end = a.end if a.end is not None else L.loaded_end(engine, a.project)
    if end is None:
        print("no demo data loaded for that project; pass --end", file=sys.stderr)
        return 2
    doc = L.export_labels(end, a.out or None)
    if not a.out:
        sys.stdout.write(json.dumps(doc, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
