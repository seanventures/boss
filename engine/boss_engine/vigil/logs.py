"""Logs for a problem's window, summarised, never dumped (DESIGN §6.2, §7 steps 8 and 11).

A health skill names each service's log sources (``investigate.logs``): a BOSS telemetry source
(``telemetry_sources``: Loki, Elastic through Grafana, Splunk, Datadog, CloudWatch ...) and a
query. For a problem's window the lines are read through that connector (read-only, bounded),
reduced to templates by ``services.telemetry_mining`` (numbers, ids and addresses become
placeholders), and only these leave this module:

- the top templates with their counts and how they compare with the hour before;
- at most ``MAX_SAMPLES`` (20) sample lines, each redacted (credentials and personal data
  masked, ``services.redaction``) and cut to ``SAMPLE_CHARS``.

Never raw dumps: the root-cause agent and the ticket matcher see templates and redacted samples
only. The summary is written to ``logs/<problem>.json`` in the run folder.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Sequence

MAX_SAMPLES = 20
SAMPLE_CHARS = 240
MAX_LINES = 5000
TOP_TEMPLATES = 12

#: Extra log readers: (connection, project_id, spec, start, end) -> [LogEvent] or None when the
#: reader does not serve this spec. Tests add a fake here.
SOURCES: list[Callable[..., Optional[list[Any]]]] = []


def log_specs(skills: Sequence[Mapping[str, Any]], services: Sequence[str]) -> list[dict]:
    """The log sources the health skills name for these services (``"*"`` matches all)."""
    out = []
    for sk in skills or ():
        for spec in ((sk.get("investigate") or {}).get("logs") or ()):
            if not isinstance(spec, Mapping):
                continue
            svc = spec.get("service") or "*"
            if svc == "*" or svc in services:
                out.append(dict(spec))
    return out


def _read(connection: Any, project_id: str, spec: Mapping[str, Any], start: int, end: int
          ) -> list[Any]:
    for reader in SOURCES:
        got = reader(connection, project_id, spec, start, end)
        if got is not None:
            return list(got)
    from ..services.reliability import ReliabilityService
    from ..services.telemetry_source import LogEvent

    if not spec.get("source"):
        return []
    out = ReliabilityService().query_telemetry(
        connection, project_id, kind="logs", query=str(spec.get("query") or ""),
        window={"start": float(start), "end": float(end)}, source_id=str(spec["source"]),
        limit=MAX_LINES)
    events = []
    for item in out.get("items") or out.get("results") or []:
        if isinstance(item, Mapping):
            events.append(LogEvent(ts=float(item.get("ts") or 0), message=str(item.get("message")
                                                                             or ""),
                                   service=str(item.get("service") or spec.get("service") or ""),
                                   level=str(item.get("level") or "info")))
    return events


def summarise(events: Sequence[Any], before: Sequence[Any] = (), *,
              name_hashes: Sequence[str] = (), names: Sequence[str] = ()) -> dict[str, Any]:
    """Templates (with counts and the change against ``before``) and redacted samples
    (``vigil.redact.line``: credentials, personal data, IPv4/IPv6, session and request ids,
    long ids, and the names of the run's ticket requesters and the skill's owners)."""
    from ..services.telemetry_mining import mine, template_of
    from .redact import line

    def redact(text: str) -> tuple[str, None]:
        return line(text, hashes=name_hashes, names=names), None

    mined = mine(list(events), top_n=TOP_TEMPLATES)
    base: dict[str, int] = {}
    for e in before:
        t = template_of(e.message)
        base[t] = base.get(t, 0) + 1
    templates = []
    for t in mined.get("top_templates") or []:
        tpl = str(t["template"])
        templates.append({"template": redact(tpl)[0][:SAMPLE_CHARS], "count": int(t["count"]),
                          "before": int(base.get(tpl, 0)),
                          "new": tpl not in base})
    samples = []
    for e in list(events):
        if len(samples) >= MAX_SAMPLES:
            break
        if str(getattr(e, "level", "")).lower() not in ("error", "fatal", "warn", "warning") \
                and len(samples) >= MAX_SAMPLES // 2:
            continue
        samples.append({"ts": int(e.ts), "level": str(e.level),
                        "line": redact(str(e.message))[0][:SAMPLE_CHARS]})
    return {"events": int(mined.get("events") or 0),
            "distinct_templates": int(mined.get("distinct_templates") or 0),
            "templates": templates, "samples": samples[:MAX_SAMPLES],
            "signals": [{k: s.get(k) for k in ("kind", "key", "score", "count")}
                        for s in (mined.get("signals") or [])][:10]}


def for_problem(connection: Any, project_id: str, skills: Sequence[Mapping[str, Any]],
                problem: Mapping[str, Any], *, name_hashes: Sequence[str] = ()
                ) -> Optional[dict[str, Any]]:
    """The log summary for one problem's window (None when no skill names a log source)."""
    specs = log_specs(skills, list(problem.get("services") or []))
    if not specs:
        return None
    start, end = int(problem["start"]), int(problem["end"])
    events: list[Any] = []
    before: list[Any] = []
    errors = []
    for spec in specs:
        try:
            events += _read(connection, project_id, spec, start, end)
            before += _read(connection, project_id, spec, max(0, start - 3600), start)
        except Exception as error:  # noqa: BLE001 — one source that fails is named, not fatal
            errors.append(f"{spec.get('source') or spec.get('name')}: {str(error)[:120]}")
    from .redact import skill_names

    out = summarise(events, before, name_hashes=name_hashes, names=skill_names(skills))
    out["sources"] = [str(s.get("name") or s.get("source") or "") for s in specs]
    if errors:
        out["errors"] = errors
    return out
