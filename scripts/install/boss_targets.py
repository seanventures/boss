#!/usr/bin/env python3
"""`boss targets`: where this project deploys, listed and added from a terminal.

    boss targets list [--json]
    boss targets add config --app NAME --env staging|production --dir ABS_PATH --health-url URL
                            [--reload-command CMD] [--reload-url URL] [--host HOST_ID] [--json]

Every command takes --project (else the working copy's project, else BOSS_PROJECT).

WHY. Demo video 2 practice run (wfr_1e86613cedad4cdcaa6d): production failed three times for want
of a production config target, after two people had approved it, and the only way to make one was
an MCP tool the panel named raw. A run now waits on "No production target for <app>" before its
card, and says this command (or Infra › Fleet › + Add › App target › Config folder) is the fix.
`add config` calls POST /v1/projects/{project}/config-targets, the route the console uses; a run
waiting on that target resumes by itself.

AUTH: the person's own token (boss login), handed over on stdin by boss.sh; never an argument,
never printed. Exit codes: 0 done, 1 refused or failed. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

EXIT_REFUSED = 1


class Boss:
    def __init__(self, api: str, token: str):
        self.api = api.rstrip("/")
        self._token = token

    def call(self, method: str, path: str, *, query: Optional[list] = None,
             body: Optional[dict] = None) -> tuple[int, Any]:
        url = self.api + path + (("?" + urllib.parse.urlencode(query, doseq=True)) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"null")
            except ValueError:
                return exc.code, None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise SystemExit(f"boss: could not reach BOSS at {self.api} ({exc}). Is BOSS running?") \
                from None


def said(body: Any, code: int) -> str:
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            detail = detail.get("message") or " ".join(
                str(detail.get(k) or "") for k in ("headline", "action")).strip() or detail.get("error")
        return str(detail or body.get("message") or body.get("error") or f"HTTP {code}")
    return f"HTTP {code}"


def fail(body: Any, code: int, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"error": said(body, code), "status": code, "body": body}))
    else:
        print(f"boss: {said(body, code)}", file=sys.stderr)
    return EXIT_REFUSED


def cmd_list(boss: Boss, args) -> int:
    code, body = boss.call("GET", "/v1/deployment-targets",
                           query=[("project_id", args.project), ("limit", 200)])
    if code != 200:
        return fail(body, code, args.json)
    if args.json:
        print(json.dumps(body))
        return 0
    items = [t for t in (body or {}).get("items") or [] if t.get("status") != "retired"]
    if not items:
        print("No deploy targets yet. Add one: boss targets add config --app NAME --env "
              "production --dir /path --health-url URL, or Infra › Fleet › + Add › App target.")
        return 0
    for t in items:
        print(f"{t.get('app_name')}\t{t.get('environment')}\t{t.get('target_kind')}\t"
              f"{t.get('status')}\t{t.get('id')}")
    return 0


def cmd_add(boss: Boss, args) -> int:
    if args.kind != "config":
        print("boss: only config targets are added here; add an app target in Infra › Fleet › "
              "+ Add › App target.", file=sys.stderr)
        return EXIT_REFUSED
    if not args.dir.startswith("/"):
        print("boss: --dir is an absolute path (the config directory on the target).",
              file=sys.stderr)
        return EXIT_REFUSED
    body: dict[str, Any] = {"app_name": args.app, "environment": args.env,
                            "directory": args.dir, "health_url": args.health_url}
    for key, value in (("reload_command", args.reload_command), ("reload_url", args.reload_url),
                       ("host_id", args.host)):
        if value:
            body[key] = value
    code, answer = boss.call(
        "POST", f"/v1/projects/{urllib.parse.quote(args.project, safe='')}/config-targets",
        body=body)
    if code not in (200, 201):
        return fail(answer, code, args.json)
    if args.json:
        print(json.dumps(answer))
        return 0
    resumed = (answer or {}).get("resumed") or []
    print(f"Added the {args.env} config target for {args.app} ({(answer or {}).get('target_id')})."
          + (f" Resumed {len(resumed)} waiting run step(s)." if resumed else ""))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="boss targets", description="Where this project deploys.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=os.environ.get("BOSS_RUNS_PROJECT")
                        or os.environ.get("BOSS_PROJECT") or "")
    common.add_argument("--json", action="store_true", help="print the API's JSON")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("list", parents=[common], help="list this project's deploy targets")
    add = sub.add_parser("add", parents=[common], help="add a deploy target")
    add.add_argument("kind", choices=["config"], help="config: a config directory")
    add.add_argument("--app", required=True, help="the system's name, e.g. 'Northgate Gateway'")
    add.add_argument("--env", required=True, choices=["staging", "production"])
    add.add_argument("--dir", required=True, help="absolute path of the config directory")
    add.add_argument("--health-url", required=True, dest="health_url",
                     help="the URL that must answer 200 after a reload")
    add.add_argument("--reload-command", dest="reload_command", default="")
    add.add_argument("--reload-url", dest="reload_url", default="")
    add.add_argument("--host", default="", help="a verified Fleet host (dh_…); empty = this machine")
    return p


def main(argv: Optional[list] = None, *, stdin=None) -> int:
    args = parser().parse_args(argv)
    if not args.project:
        print("boss: which project? Pass --project, or run this inside a working copy from "
              "boss clone.", file=sys.stderr)
        return EXIT_REFUSED
    token = (stdin or sys.stdin).readline().strip()
    if not token:
        print("boss: no token on stdin (boss targets is started by boss.sh).", file=sys.stderr)
        return EXIT_REFUSED
    boss = Boss(os.environ.get("BOSS_RUNS_API") or "http://127.0.0.1:8000", token)
    handler = {"list": cmd_list, "add": cmd_add}[args.command]
    try:
        return handler(boss, args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
