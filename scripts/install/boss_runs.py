#!/usr/bin/env python3
"""`boss runs`: find, follow, inspect, stop and purge runs from a terminal or a script (BOSSAPP-1519, BOSSAPP-1517).

    boss runs list    [--tag k=v]... [--status S]... [--workflow KEY]... [--limit N] [--cursor C] [--all]
    boss runs show    RUN_ID
    boss runs inspect RUN_ID [--kind workflow|build|meeting|deploy]
    boss runs follow  RUN_ID [--interval SECONDS]
    boss runs tag     RUN_ID k=v... [--remove KEY]...
    boss runs cancel  [filters] [RUN_ID...] [--reason TEXT] [--limit N] [--dry-run] [--yes]
    boss runs purge   [filters] [RUN_ID...] --reason TEXT [--limit N] [--dry-run] [--yes]

Every command takes --project (else the working copy's project, else BOSS_PROJECT) and --json.

SCRIPTS: with --json the output is the API's own JSON, one document per command (`follow` prints
one JSON object per line as the run changes), so a script reads the same fields the console does:
`list` is {project_id, filter, total, runs, next_cursor}; `cancel`/`purge` are {preview, result}.
Exit codes: 0 done, 1 refused or failed, 2 needs confirmation (no --yes and no terminal),
3 the selection changed between the preview and the confirmation (nothing was done).

CONFIRMATION. cancel and purge always preview first (POST .../runs/bulk/preview) and act only for
exactly the runs shown (the preview's `selection`, sent back) — the API refuses if any run in the
selection changed meanwhile. They
ask on the terminal, or need --yes. A batch is at most 100 runs; the preview says how many remain.

AUTH: the person's own token (boss login), handed over on stdin by boss.sh; never an argument,
never printed. `follow` polls the run (GET /v1/workflow-runs/{id}) until it is over. Stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

FINISHED = {"completed", "failed", "deadlettered", "cancelled", "compensated"}
EXIT_REFUSED, EXIT_CONFIRM, EXIT_CHANGED = 1, 2, 3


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
            detail = detail.get("message") or detail.get("error")
        return str(detail or body.get("message") or body.get("error") or f"HTTP {code}")
    return f"HTTP {code}"


def fail(body: Any, code: int, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"error": said(body, code), "status": code, "body": body}))
    else:
        print(f"boss: {said(body, code)}", file=sys.stderr)
    return EXIT_REFUSED


def filters(args) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if args.tag:
        out["tag"] = list(args.tag)
    if args.status:
        out["status"] = [s for v in args.status for s in v.split(",") if s]
    if args.workflow:
        out["workflow"] = [w for v in args.workflow for w in v.split(",") if w]
    return out


def tags_text(tags: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in sorted((tags or {}).items()))


def cmd_list(boss: Boss, args) -> int:
    query: list = [("project_id", args.project), ("limit", args.limit)]
    for key, values in filters(args).items():
        query += [(key, v) for v in values]
    if args.include_test:
        query.append(("include_test", "true"))
    runs: list = []
    cursor = args.cursor
    while True:
        code, body = boss.call("GET", "/v1/delivery-workflows/runs/search",
                               query=query + ([("cursor", cursor)] if cursor else []))
        if code != 200:
            return fail(body, code, args.json)
        runs += body.get("runs") or []
        cursor = body.get("next_cursor")
        if not args.all or not cursor:
            break
    body = {**body, "runs": runs, "next_cursor": cursor}
    if args.json:
        print(json.dumps(body, indent=2))
        return 0
    if not runs:
        print("  no runs match")
        return 0
    for run in runs:
        print("  %-22s %-12s %-28s %-26s %s" % (
            run["id"], run["status"], (run.get("workflow_key") or "")[:28],
            (run.get("title") or "")[:26], tags_text(run.get("tags"))))
    shown = f"{len(runs)} of {body.get('total', len(runs))}"
    print(f"  {shown}" + (f" · more: --cursor {cursor}" if cursor else ""))
    return 0


def _run(boss: Boss, project: str, run_id: str) -> tuple[int, Any]:
    return boss.call("GET", f"/v1/workflow-runs/{urllib.parse.quote(run_id)}",
                     query=[("project_id", project)])


def cmd_show(boss: Boss, args) -> int:
    code, body = _run(boss, args.project, args.run_id)
    if code != 200:
        return fail(body, code, args.json)
    if args.json:
        print(json.dumps(body, indent=2))
        return 0
    print(f"  {body.get('id')}  {body.get('status')}  {tags_text(body.get('tags') or {})}")
    if body.get("blocked_reason"):
        # "Waiting on Claude Code sign-in · since 13:02 UTC · …" — the console's own sentence.
        print(f"  {body['blocked_reason']}")
    for step in body.get("steps") or []:
        print("    %-24s %s" % (step.get("step_id"), step.get("status")))
    return 0


def _format_cost_usd(micros: Any) -> str:
    try:
        val = max(0, int(micros or 0))
    except (TypeError, ValueError):
        val = 0
    usd = val / 1_000_000
    if usd == 0:
        return "$0.00"
    if usd < 0.01:
        return f"${usd:.4f}"
    return f"${usd:.2f}"


def _format_duration_ms(ms: Any) -> str:
    if ms is None:
        return "-"
    try:
        val = int(ms)
    except (TypeError, ValueError):
        return "-"
    if val < 0:
        return "-"
    if val < 1000:
        return f"{val}ms"
    secs = val / 1000.0
    if secs < 60:
        return f"{secs:.1f}s"
    mins = int(secs // 60)
    rem = int(round(secs % 60))
    return f"{mins}m {rem}s" if rem else f"{mins}m"


def format_inspect_text(body: dict[str, Any]) -> str:
    """Format a unified run inspection payload for terminal display (BOSSAPP-1517)."""
    lines: list[str] = []
    run_id = body.get("run_id") or body.get("id") or ""
    run_kind = body.get("run_kind") or "workflow"
    status = body.get("status") or "unknown"
    title = body.get("title") or ""
    cost = _format_cost_usd(body.get("cost_usd_micros"))
    dur = _format_duration_ms(body.get("duration_ms"))
    header = f"  [{run_kind}] {run_id}  status={status}  duration={dur}  cost={cost}"
    if title and title != run_id:
        header += f"  ({title})"
    lines.append(header)
    env = body.get("waiting_on_environment") or {}
    if env.get("words"):
        # "Waiting on the network · since 13:02 UTC · Check this host's network …" — the
        # console's words (environment_blockers, BOSSAPP-1561).
        lines.append(f"  {env['words']}" + (f" · {env['fix']}" if env.get("fix") else ""))

    steps = body.get("steps") or []
    lines.append("  Steps:")
    if not steps:
        lines.append("    (none)")
    for step in steps:
        sid = step.get("step_id") or ""
        st = step.get("status") or ""
        att = int(step.get("attempt") or 0)
        max_att = int(step.get("max_attempts") or 1)
        retries = int(step.get("retries") or 0)
        retry_tag = f"  retries={retries}" if retries else ""
        prov = f"  by={step['provenance']}" if step.get("provenance") else ""
        step_cost = (
            f"  cost={_format_cost_usd(step.get('cost_usd_micros'))}"
            if step.get("cost_usd_micros")
            else ""
        )
        lines.append(
            f"    {sid:<22} {st:<12} attempt={att}/{max_att}{retry_tag}{step_cost}{prov}"
        )
        preview = str(step.get("output_preview") or "").strip()
        if preview:
            lines.append(f"      output: {preview[:120]}")
        if step.get("error"):
            lines.append(f"      error: {step['error']}")

    waits = body.get("waits") or []
    if waits:
        lines.append("  Waits:")
        for w in waits:
            w_kind = w.get("wait_kind") or "wait"
            w_step = w.get("step_id") or "-"
            w_status = w.get("status") or ""
            w_on = f"  waiting_on={w['waiting_on']}" if w.get("waiting_on") else ""
            w_reason = f"  reason={w['reason']}" if w.get("reason") else ""
            lines.append(f"    {w_kind:<10} step={w_step:<18} status={w_status}{w_on}{w_reason}")

    receipts = body.get("receipts") or []
    if receipts:
        lines.append("  Receipts:")
        for r in receipts:
            rid = r.get("receipt_id") or ""
            eff = r.get("effect_kind") or r.get("kind") or ""
            rst = r.get("status") or ""
            dk = r.get("dedupe_key") or ""
            lines.append(f"    {rid:<24} {eff:<24} {rst:<12} dedupe={dk}")

    lines.append(f"  Cost: {cost} ({int(body.get('cost_usd_micros') or 0)} usd_micros)")
    return "\n".join(lines)


def cmd_inspect(boss: Boss, args) -> int:
    query: list[tuple[str, Any]] = [("project_id", args.project)]
    if getattr(args, "kind", None):
        query.append(("run_kind", args.kind))
    code, body = boss.call(
        "GET",
        f"/v1/runs/{urllib.parse.quote(args.run_id)}/inspect",
        query=query,
    )
    if code != 200:
        return fail(body, code, args.json)
    if args.json:
        print(json.dumps(body, indent=2))
        return 0
    print(format_inspect_text(body))
    return 0


def cmd_follow(boss: Boss, args) -> int:
    last: dict[str, str] = {}
    status = ""
    while True:
        code, body = _run(boss, args.project, args.run_id)
        if code != 200:
            return fail(body, code, args.json)
        status = str(body.get("status") or "")
        changes = []
        for step in body.get("steps") or []:
            key = f"{step.get('step_id')}#{step.get('iteration', 0)}"
            if last.get(key) != step.get("status"):
                last[key] = str(step.get("status"))
                changes.append({"step_id": step.get("step_id"), "status": step.get("status")})
        if last.get("") != status:
            last[""] = status
            changes.append({"run": body.get("id"), "status": status})
        said = str(body.get("blocked_reason") or "")
        if said and last.get("blocked_reason") != said:
            last["blocked_reason"] = said
            changes.append({"run": body.get("id"), "status": status, "reason": said})
        for change in changes:
            if args.json:
                print(json.dumps(change), flush=True)
            elif "reason" in change:
                print(f"  run {change['run']}: {change['reason']}", flush=True)
            elif "run" in change:
                print(f"  run {change['run']}: {change['status']}", flush=True)
            else:
                print(f"    {change['step_id']}: {change['status']}", flush=True)
        if status in FINISHED:
            return 0 if status == "completed" else EXIT_REFUSED
        time.sleep(max(1.0, float(args.interval)))


def cmd_tag(boss: Boss, args) -> int:
    pairs = {}
    for term in args.tags:
        if "=" not in term:
            print(f"boss: {term!r} is not key=value", file=sys.stderr)
            return EXIT_REFUSED
        k, v = term.split("=", 1)
        pairs[k] = v
    code, body = boss.call("POST", f"/v1/delivery-workflows/runs/{urllib.parse.quote(args.run_id)}/tags",
                           body={"project_id": args.project, "set": pairs,
                                 "remove": list(args.remove or [])})
    if code != 200:
        return fail(body, code, args.json)
    print(json.dumps(body, indent=2) if args.json else f"  {args.run_id}: {tags_text(body['tags'])}")
    return 0


def _confirm(question: str) -> Optional[bool]:
    """True/False from the terminal; None when there is no terminal to ask on."""
    try:
        with open("/dev/tty", "r+") as tty:
            tty.write(question + " [y/N] ")
            tty.flush()
            return tty.readline().strip().lower() in ("y", "yes")
    except OSError:
        return None


def cmd_bulk(boss: Boss, args) -> int:
    action = args.command
    body: dict[str, Any] = {"project_id": args.project, **filters(args),
                            "run_ids": list(args.run_ids or []), "include_test": args.include_test}
    if args.limit:
        body["limit"] = args.limit
    code, preview = boss.call("POST", "/v1/delivery-workflows/runs/bulk/preview",
                              body={**body, "action": action})
    if code != 200:
        return fail(preview, code, args.json)
    verb = {"cancel": "Stop", "purge": "Purge"}[action]
    if not args.json:
        print(f"  {preview['matched']} run(s) match; {verb.lower()} {preview['count']} now"
              + (f", {preview['remaining']} more after" if preview.get("remaining") else "") + ".")
        for item in preview.get("refused") or []:
            print(f"    left out {item['id']}: {item['reason']}")
        if preview.get("not_applicable"):
            na = preview["not_applicable"]
            print(f"    left out {na['count']} {na['reason']}")
    if args.dry_run or not preview["count"]:
        if args.json:
            print(json.dumps({"preview": preview, "result": None}, indent=2))
        return 0
    if not args.yes:
        answer = _confirm(f"{verb} {preview['count']} run(s)?")
        if answer is None:
            if args.json:
                print(json.dumps({"preview": preview, "result": None,
                                  "error": "confirm with --yes"}, indent=2))
            else:
                print("boss: nothing done; confirm with --yes (no terminal to ask on).",
                      file=sys.stderr)
            return EXIT_CONFIRM
        if not answer:
            print("  nothing done.")
            return 0
    code, result = boss.call("POST", f"/v1/delivery-workflows/runs/bulk/{action}",
                             body={**body, "selection": preview["selection"], "reason": args.reason})
    if code == 409 and isinstance(result, dict) and result.get("error") == "selection_changed":
        if args.json:
            print(json.dumps({"preview": result.get("preview"), "result": None,
                              "error": said(result, code)}, indent=2))
        else:
            print(f"boss: {said(result, code)}", file=sys.stderr)
        return EXIT_CHANGED
    if code != 200:
        return fail(result, code, args.json)
    if args.json:
        print(json.dumps({"preview": preview, "result": result}, indent=2))
        return 0
    done = result.get("cancelled") if action == "cancel" else result.get("deleted")
    print(f"  {'stopped' if action == 'cancel' else 'purged'} {len(done or [])} run(s)"
          + (" · recorded in the audit log" if result.get("audited") else ""))
    for item in result.get("refused") or []:
        print(f"    refused {item['id']}: {item['reason']}")
    return 0


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=os.environ.get("BOSS_RUNS_PROJECT") or "")
    common.add_argument("--json", action="store_true")
    flt = argparse.ArgumentParser(add_help=False)
    flt.add_argument("--tag", action="append", help="k=v, or k for 'has k' (repeatable)")
    flt.add_argument("--status", action="append")
    flt.add_argument("--workflow", action="append")
    flt.add_argument("--include-test", action="store_true")
    top = argparse.ArgumentParser(prog="boss runs", description=__doc__.split("\n\n")[0])
    sub = top.add_subparsers(dest="command", required=True)
    p = sub.add_parser("list", parents=[common, flt])
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--cursor")
    p.add_argument("--all", action="store_true", help="follow the cursor to the last page")
    for name in ("show", "follow"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("run_id")
        if name == "follow":
            p.add_argument("--interval", type=float, default=2.0)
    p = sub.add_parser("inspect", parents=[common])
    p.add_argument("run_id")
    p.add_argument("--kind", choices=("workflow", "build", "meeting", "deploy"),
                   help="Optional run kind hint")
    p = sub.add_parser("tag", parents=[common])
    p.add_argument("run_id")
    p.add_argument("tags", nargs="*")
    p.add_argument("--remove", action="append")
    for name in ("cancel", "purge"):
        p = sub.add_parser(name, parents=[common, flt])
        p.add_argument("run_ids", nargs="*")
        p.add_argument("--reason", default="" if name == "cancel" else None,
                       required=name == "purge")
        p.add_argument("--limit", type=int)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--yes", action="store_true")
    return top


def main(argv: Optional[list] = None, *, stdin=None) -> int:
    args = parser().parse_args(argv)
    if not args.project:
        print("boss: which project? Pass --project, or run this inside a working copy from "
              "boss clone.", file=sys.stderr)
        return EXIT_REFUSED
    token = (stdin or sys.stdin).readline().strip()
    if not token:
        print("boss: no token on stdin (boss runs is started by boss.sh).", file=sys.stderr)
        return EXIT_REFUSED
    boss = Boss(os.environ.get("BOSS_RUNS_API") or "http://127.0.0.1:8000", token)
    handler = {"list": cmd_list, "show": cmd_show, "inspect": cmd_inspect,
               "follow": cmd_follow, "tag": cmd_tag,
               "cancel": cmd_bulk, "purge": cmd_bulk}[args.command]
    try:
        return handler(boss, args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
