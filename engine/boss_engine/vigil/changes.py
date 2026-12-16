"""The change feed: what changed around a run's period (DESIGN §7 steps 2, 7 and 11).

Read where BOSS has it, never invented:

- **deploys** BOSS ran: ``deployment_runs`` of the org's projects that finished in the window
  (an app's name is matched to a health-skill service by name);
- **releases and merged pull requests** of the health skills' repositories, through the
  project's GitHub client (``release_scope.github_for``), when one can be made;
- **planned maintenance windows** declared in the health skills;
- **holidays** come from Vigil settings and are checked by ``verify.check_changes`` directly.

Every event is ``{kind, at, end?, title, service?, region?, ref, source}``; ``at`` is epoch
seconds. The feed is written to ``changes.json`` in the run folder (the report's "Changes in the
period" and the root-cause context read it). Titles are trimmed; no bodies are kept.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

#: Changes this long before the period are kept (a deploy just before Monday explains Monday).
LEAD_S = 6 * 3600
MAX_EVENTS = 500
TITLE_MAX = 160

#: Extra feeds: (connection, app_settings, scope, start, end) -> events. Tests add to it.
FEEDS: list[Callable[..., list[dict[str, Any]]]] = []


def _ts(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return int(v)
    if isinstance(v, datetime):
        return int((v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp())
    try:
        s = str(v).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    except ValueError:
        return None


def _event(kind: str, at: int, title: str, *, ref: str = "", source: str = "",
           service: Any = None, region: Any = None, end: Optional[int] = None) -> dict[str, Any]:
    out = {"kind": kind, "at": int(at), "title": str(title or "")[:TITLE_MAX], "ref": str(ref),
           "source": source}
    if end is not None:
        out["end"] = int(end)
    if service:
        out["service"] = service
    if region:
        out["region"] = region
    return out


def maintenance_from_skills(skills: Sequence[Mapping[str, Any]], start: int, end: int
                            ) -> list[dict[str, Any]]:
    """Planned maintenance windows from the health skills (``maintenance:`` entries), including
    weekly/daily recurring ones unrolled over the window."""
    out = []
    for sk in skills or ():
        for w in sk.get("maintenance") or ():
            if not isinstance(w, Mapping):
                continue
            ws, we = _ts(w.get("start")), _ts(w.get("end"))
            if ws is None or we is None or we <= ws:
                continue
            every = {"day": 86400, "week": 7 * 86400}.get(str(w.get("every") or ""))
            svc = w.get("services") or w.get("service") or sk.get("services")
            svc = None if svc in ("*", ["*"]) else svc
            reg = w.get("regions") or w.get("region")
            title = str(w.get("title") or w.get("reason") or "planned maintenance")
            if every:
                k0 = (start - LEAD_S - ws) // every
                for k in range(int(k0), int((end - ws) // every) + 1):
                    s0, e0 = ws + k * every, we + k * every
                    if e0 >= start - LEAD_S and s0 <= end:
                        out.append(_event("maintenance", s0, title, end=e0, service=svc,
                                          region=reg, source=f"skill:{sk.get('name')}"))
            elif we >= start - LEAD_S and ws <= end:
                out.append(_event("maintenance", ws, title, end=we, service=svc, region=reg,
                                  source=f"skill:{sk.get('name')}"))
    return out


def _services(skills: Sequence[Mapping[str, Any]]) -> set[str]:
    out: set[str] = set()
    for sk in skills or ():
        svc = sk.get("services")
        if isinstance(svc, (list, tuple)):
            out |= {str(s) for s in svc}
    return out


def deploys_from_boss(connection: Any, org_id: str, start: int, end: int,
                      services: set[str]) -> list[dict[str, Any]]:
    """Deploys BOSS ran in the org that finished (or started) in the window."""
    from sqlalchemy import text

    try:
        with connection.begin_nested():
            rows = connection.execute(text(
                "SELECT d.id, d.app_name, d.environment, d.commit_ref, d.status, "
                "COALESCE(d.finished_at, d.started_at, d.created_at) AS at "
                "FROM deployment_runs d JOIN projects p ON p.id = d.project_id "
                "JOIN workspaces w ON w.id = p.workspace_id WHERE w.org_id = :o "
                "AND COALESCE(d.finished_at, d.started_at, d.created_at) BETWEEN "
                "to_timestamp(:s) AND to_timestamp(:e) ORDER BY at LIMIT :n"),
                {"o": org_id, "s": start - LEAD_S, "e": end, "n": MAX_EVENTS}).mappings().all()
    except Exception:  # noqa: BLE001 — a feed that cannot be read is an empty feed, said in the report
        return []
    out = []
    for r in rows:
        app = str(r["app_name"] or "")
        svc = app if app in services else None
        out.append(_event("deploy", _ts(r["at"]) or start,
                          f"{app} to {r['environment']}"
                          + (f" @ {str(r['commit_ref'])[:12]}" if r["commit_ref"] else "")
                          + (f" ({r['status']})" if r["status"] not in ("succeeded", "healthy")
                             else ""),
                          ref=str(r["id"]), source="boss:deployment_runs", service=svc))
    return out


def repo_changes(connection: Any, app_settings: Any, project_id: str,
                 skills: Sequence[Mapping[str, Any]], start: int, end: int
                 ) -> list[dict[str, Any]]:
    """Releases and merged pull requests of the repositories the health skills name."""
    from ..services.release_scope import github_for

    out: list[dict[str, Any]] = []
    for sk in skills or ():
        for repo in ((sk.get("investigate") or {}).get("repos") or ()):
            if not isinstance(repo, Mapping) or not repo.get("repo"):
                continue
            name, svc = str(repo["repo"]), repo.get("service")
            gh = github_for(connection, app_settings, project_id, name)
            if gh is None:
                continue
            try:
                pulls = gh._request("GET", f"/repos/{name}/pulls?state=closed&sort=updated"
                                           "&direction=desc&per_page=100") or []
                for pr in pulls if isinstance(pulls, list) else []:
                    at = _ts(pr.get("merged_at"))
                    if at is not None and start - LEAD_S <= at <= end:
                        out.append(_event("pr_merged", at, f"#{pr.get('number')} {pr.get('title')}",
                                          ref=str(pr.get("html_url") or ""), service=svc,
                                          source=f"github:{name}"))
                rels = gh._request("GET", f"/repos/{name}/releases?per_page=50") or []
                for rel in rels if isinstance(rels, list) else []:
                    at = _ts(rel.get("published_at"))
                    if at is not None and start - LEAD_S <= at <= end:
                        out.append(_event("release", at, str(rel.get("name") or rel.get("tag_name")),
                                          ref=str(rel.get("html_url") or ""), service=svc,
                                          source=f"github:{name}"))
            except Exception:  # noqa: BLE001 — one repository that cannot be read is skipped
                continue
    return out


def demo_changes(connection: Any, scope: Mapping[str, Any], start: int, end: int
                 ) -> list[dict[str, Any]]:
    """The demo fleet's change feed (``vigil.demo.fleet.change_events``) when the task reads the
    demo floor: a boss_floor source whose project holds the loaded demo."""
    from sqlalchemy import text as sql

    try:
        with connection.begin_nested():
            row = connection.execute(sql(
                "SELECT kind, config FROM vigil_sources WHERE org_id = :o AND id = :i"),
                {"o": str(scope.get("org_id") or ""),
                 "i": str(scope.get("source_id") or "")}).mappings().first()
            if row is None or row["kind"] != "boss_floor":
                return []
            from .demo.load import loaded_end

            demo_end = loaded_end(lambda: _Same(connection),
                                  str((row["config"] or {}).get("project_id") or ""))
    except Exception:  # noqa: BLE001 — no demo here
        return []
    if not demo_end:
        return []
    from .demo.fleet import change_events

    return [e for e in change_events(int(demo_end))
            if start - LEAD_S <= int(e["at"]) <= end]


class _Same:
    """A context manager handing back the caller's connection (demo.load._connect_of)."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def __enter__(self) -> Any:
        return self.connection

    def __exit__(self, *exc: Any) -> bool:
        return False


def configured(connection: Any, scope: Mapping[str, Any]) -> bool:
    """Does this task HAVE a change feed? Its health skills name repositories (releases, merged
    PRs), maintenance windows or services (BOSS's deploys are matched to them by name), it reads
    the demo floor (its own feed), or an extra feed is installed. Without one, a root cause can
    only explain the symptom: the card says so (rootcause.NO_FEED_CAVEAT)."""
    skills = list((scope.get("health_model") or {}).get("skills") or [])
    for sk in skills:
        inv = sk.get("investigate") or {}
        if inv.get("repos") or sk.get("maintenance") or inv.get("maintenance") or _services([sk]):
            return True
    if FEEDS:
        return True
    try:
        start, end = int(scope["period"]["start"]), int(scope["period"]["end"])
        return bool(demo_changes(connection, scope, start, end))
    except Exception:  # noqa: BLE001
        return False


def collect(connection: Any, app_settings: Any, scope: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every known change around the scope's period, oldest first, at most MAX_EVENTS."""
    start, end = int(scope["period"]["start"]), int(scope["period"]["end"])
    skills = list((scope.get("health_model") or {}).get("skills") or [])
    events = maintenance_from_skills(skills, start, end)
    events += deploys_from_boss(connection, str(scope.get("org_id") or ""), start, end,
                                _services(skills))
    try:
        events += repo_changes(connection, app_settings, str(scope.get("project_id") or ""),
                               skills, start, end)
    except Exception:  # noqa: BLE001
        pass
    events += demo_changes(connection, scope, start, end)
    for feed in FEEDS:
        try:
            events += list(feed(connection, app_settings, scope, start, end) or [])
        except Exception:  # noqa: BLE001
            continue
    events.sort(key=lambda e: (int(e.get("at") or 0), str(e.get("kind")), str(e.get("ref"))))
    return events[:MAX_EVENTS]


def in_window(events: Sequence[Mapping[str, Any]], start: int, end: int, *,
              lead_s: int = 2 * 3600) -> list[dict[str, Any]]:
    return [dict(e) for e in events if start - lead_s <= int(e.get("at") or 0) <= end]
