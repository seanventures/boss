"""Customer impact: tickets that match a problem (DESIGN §7 step 8, BUILD S5).

A ticket matches a problem when it was opened in the problem's window plus ``follow_s`` (24 h by
default; Vigil settings ``impact.follow_s``) AND it shares at least one of:

- **service**: a service, component, label or CMDB CI that the health skill maps to one of the
  problem's services (``investigate.tickets.services: {svc: {components, labels, ci,
  keywords}}``), or the service's own name in the ticket's title;
- **region**: one of the problem's regions, or an alias the skill maps to it
  (``investigate.tickets.regions: {region: [aliases]}``);
- **error signature**: the fixed words of one of the problem's log templates (the templates
  ``vigil.logs`` mined for its window) appear in the ticket's title or text.

Each match is scored (0..1) from those reasons and how soon after the start it was opened, and
keeps its reasons in words. An optional embedding similarity (``impact.embedding_similarity``,
off by default) adds the cosine between the ticket's title and the problem's title and
templates, through the project's governed Embedding model slot.

WHAT IS STORED (``impact.json``): ticket keys, titles, providers, links and match reasons. Never
bodies, reporters or customer names. Tickets opened in the period that match no problem are
counted per hour and an hour with ``spike_factor`` times the usual rate (and at least
``SPIKE_MIN``) is reported as an unmatched spike.

Ticket sources (``sources_for``): every ticket system connected to the Operations project
through BOSS's tickets connectors (Jira, Linear, GitHub Issues, Azure DevOps, Plane), and
ServiceNow incidents through a ServiceNow intake connection of the project when there is one.
BOSS has no Zendesk connector. ``SOURCES`` lets a test add a fake.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

FOLLOW_S = 24 * 3600
SPIKE_MIN = 3
TITLE_MAX = 200

#: Extra ticket sources: (context, start, end) -> [Ticket]. Tests add a fake.
SOURCES: list[Callable[..., list["Ticket"]]] = []

#: The matcher (problems, period, context) -> dict: ``match_problems`` (set below); a test may
#: replace it.
MATCHER: Optional[Callable[..., dict]] = None


@dataclass
class Ticket:
    """A ticket as the matcher reads it. ``text`` is read for the error signature and never
    stored; ``customer`` is never stored either."""
    key: str
    title: str
    created_at: int
    provider: str = ""
    url: str = ""
    labels: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    ci: list[str] = field(default_factory=list)
    service: str = ""
    region: str = ""
    text: str = ""
    customer: str = ""
    #: Who filed it (reporter, caller): read to redact the name everywhere, never stored.
    requester: str = ""

    severity: Optional[int] = None
    started_at: Optional[int] = None
    ended_at: Optional[int] = None
    channel: str = "Unclassified"
    service_roles: tuple[str, ...] = ()
    cause: str = ""
    impact_text: str = ""
    closed_at: Optional[int] = None
    mitigation: str = ""
    related: list[str] = field(default_factory=list)
    reference_ids: frozenset[str] = field(default_factory=frozenset, repr=False)

    def overlaps(self, start, end):
        when = self.started_at if self.started_at is not None else self.created_at
        if when >= end:
            return False
        if when >= start:
            return True
        # Without a recorded start or end an old open ticket has no dated evidence this week.
        boundary = self.ended_at if self.ended_at is not None else self.closed_at
        return boundary > start if boundary is not None else self.started_at is not None

    def evidence(self, hashes):
        from .redact import line
        return {k: line(v, hashes=hashes, names=self.names())[:500]
                for k, v in (("reported_cause", self.cause), ("reported_impact", self.impact_text),
                             ("mitigation", self.mitigation)) if v}

    def names(self) -> list[str]:
        """Names masked in this ticket's own stored title: its customer and requester."""
        return [n for n in (self.customer, self.requester) if n]

    def people(self) -> list[str]:
        """The PEOPLE this ticket names (its requester): what a run redacts from prose it
        keeps, such as root-cause text (#549 re-test P-5)."""
        return [n for n in (self.requester,) if n]

    def stored(self, hashes: Sequence[str] = ()) -> dict[str, Any]:
        from .redact import line

        return {"key": self.key, "title": line(self.title, hashes=hashes,
                                               names=self.names())[:TITLE_MAX],
                "provider": self.provider, "url": self.url, "created_at": _iso(self.created_at)}


def _iso(ts: Optional[int]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def match(problems: Sequence[Mapping[str, Any]], period: tuple[int, int],
          context: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    if MATCHER is not None:
        return MATCHER(problems, period, context or {})
    return {"tickets": [], "by_problem": {}, "matched": 0,
            "note": "ticket matching is not connected"}


# ── words ─────────────────────────────────────────────────────────────────────────────────────

_WORD = re.compile(r"[a-z][a-z0-9]+")
_STOP = frozenset("""the and or of to in on at for from by with is are was were be been not
can cannot this that its after before when while then into over under our we you your they
please help""".split())
_PLACEHOLDER = re.compile(r"<[^>]*>|\[[A-Z_]+\]|\{[^}]*\}")


def words(text: str) -> list[str]:
    return [w for w in _WORD.findall(str(text or "").lower()) if w not in _STOP and len(w) > 2]


def signature_phrases(templates: Iterable[Mapping[str, Any]], limit: int = 8) -> list[str]:
    """The fixed words of each log template (placeholders dropped), as phrases of 2+ words."""
    out = []
    for t in templates:
        fixed = _PLACEHOLDER.sub(" ", str(t.get("template") or ""))
        ws = words(fixed)
        if len(ws) >= 2:
            out.append(" ".join(ws[:8]))
        if len(out) >= limit:
            break
    return out


def _phrase_hit(phrase: str, text_words: set[str], text: str) -> Optional[str]:
    """A bigram of the template's words in order, or 60% of a 3+ word template."""
    ws = phrase.split()
    if len(ws) < 2:
        return None
    low = " ".join(words(text))
    for i in range(len(ws) - 1):
        bigram = f"{ws[i]} {ws[i + 1]}"
        if f" {bigram} " in f" {low} ":
            return bigram
    hit = [w for w in ws if w in text_words]
    if len(ws) >= 3 and len(hit) / len(ws) >= 0.6:
        return " ".join(hit[:4])
    return None


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(s or "").lower()).strip("-")


# ── the skill's mapping ───────────────────────────────────────────────────────────────────────

@dataclass
class TicketMap:
    """The health skills' ticket mapping, merged (``investigate.tickets``)."""
    services: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    regions: dict[str, set[str]] = field(default_factory=dict)


def mapping_of(skills: Sequence[Mapping[str, Any]]) -> TicketMap:
    m = TicketMap()
    for sk in skills or ():
        tk = (sk.get("investigate") or {}).get("tickets") or {}
        for svc, d in (tk.get("services") or {}).items():
            cur = m.services.setdefault(str(svc), {"components": set(), "labels": set(),
                                                   "ci": set(), "keywords": set()})
            for k in cur:
                cur[k] |= {_norm(x) for x in (d or {}).get(k) or [] if str(x).strip()}
        for reg, aliases in (tk.get("regions") or {}).items():
            m.regions.setdefault(str(reg), set()).update(_norm(a) for a in aliases or [])
    return m


# ── matching ──────────────────────────────────────────────────────────────────────────────────

def _service_reason(t: Ticket, services: Sequence[str], m: TicketMap) -> Optional[str]:
    comps, labels, cis = ({_norm(c) for c in t.components}, {_norm(c) for c in t.labels},
                          {_norm(c) for c in t.ci})
    hay = f"-{_norm(t.title + ' ' + t.text[:2000])}-"
    for svc in services:
        d = m.services.get(svc) or {}
        for what, have, want in (("component", comps, d.get("components") or set()),
                                 ("label", labels, d.get("labels") or set()),
                                 ("CMDB CI", cis, d.get("ci") or set())):
            hit = sorted(have & want)
            if hit:
                return f"{what} {hit[0]} is {svc}"
        if t.service and _norm(t.service) in ({_norm(svc)} | (d.get("components") or set())):
            return f"service {t.service} is {svc}"
        for kw in sorted((d.get("keywords") or set()) | {_norm(svc)}):
            if kw and f"-{kw}-" in hay:
                return f"mentions {kw.replace('-', ' ')} ({svc})"
    return None


def _region_reason(t: Ticket, regions: Sequence[str], m: TicketMap) -> Optional[str]:
    hay = f"-{_norm(' '.join([t.title, t.region, ' '.join(t.labels), t.text[:2000]]))}-"
    for reg in regions:
        for alias in sorted({_norm(reg)} | m.regions.get(reg, set())):
            if alias and f"-{alias}-" in hay:
                return f"region {reg}" + (f" ({alias})" if alias != _norm(reg) else "")
    return None


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    num = sum(x * y for x, y in zip(a, b))
    da = math.sqrt(sum(x * x for x in a)) or 1.0
    db = math.sqrt(sum(y * y for y in b)) or 1.0
    return num / (da * db)


def score_ticket(t: Ticket, problem: Mapping[str, Any], m: TicketMap, phrases: Sequence[str],
                 follow_s: int, *, similarity: Optional[float] = None,
                 hashes: Sequence[str] = ()) -> Optional[dict[str, Any]]:
    """The match (score and reasons) of one ticket against one problem, or None: it must be in
    the window AND share a service, a region or the error signature."""
    start, end = int(problem["start"]), int(problem["end"])
    when = t.started_at if t.started_at is not None else t.created_at
    if not start <= when <= end + int(follow_s) and not (
            t.started_at is not None and t.started_at < start and t.ended_at is not None and t.ended_at > start):
        return None
    reasons: list[str] = []
    score = 0.0
    s_reason = _service_reason(t, list(problem.get("services") or []), m)
    if s_reason:
        reasons.append(s_reason)
        score += 0.4
    r_reason = _region_reason(t, list(problem.get("regions") or []), m)
    if r_reason:
        reasons.append(r_reason)
        score += 0.2
    text = t.title + " " + t.text[:4000]
    tw = set(words(text))
    sig = next((h for p in phrases for h in [_phrase_hit(p, tw, text)] if h), None)
    if sig:
        reasons.append(f"error signature '{sig}'")
        score += 0.4
    if r_reason and not sig:
        # Scope and two distinct identifying terms are independent evidence. A region
        # by itself stays below the normal matching threshold.
        ignore = {"total", "region", "service", "request", "requests", "rate", "signal",
                  "seconds", "high", "count", "metric", "number", "error", "errors", "alarm"}
        terms = set(words(" ".join(problem.get("signals") or []))) - ignore
        terms -= set(words(" ".join(problem.get("regions") or [])))
        hit = sorted(terms.intersection(words(t.title)))
        if len(hit) >= 2:
            reasons.append("shared signal terms " + ", ".join(hit[:4]))
            score += 0.3
    if not reasons:
        return None
    if similarity is not None and similarity > 0.5:
        reasons.append(f"similar text ({similarity:.2f})")
        score += 0.2 * min(1.0, (similarity - 0.5) / 0.4)
    lag = max(0, int(when) - start)
    span = max(1, end - start + int(follow_s))
    score += 0.2 * (1 - lag / span)
    after = int(when) - end
    reasons.append("recorded incident interval overlaps the problem" if t.started_at is not None and after <= 0
                   else "opened during the problem" if after <= 0
                   else "opened just after it ended" if after < 3600
                   else f"opened {after // 3600} h after it ended")
    return {**t.stored(hashes), **t.evidence(hashes), "score": round(min(1.0, score), 3), "reasons": reasons}


def unmatched_spikes(tickets: Sequence[Ticket], period: tuple[int, int], factor: float
                     ) -> list[dict[str, Any]]:
    """Hours in the period with ``factor`` times the usual rate of tickets no problem matched."""
    start, end = int(period[0]), int(period[1])
    hours = max(1, (end - start) // 3600)
    counts: dict[int, list[Ticket]] = {}
    for t in tickets:
        if start <= t.created_at < end:
            counts.setdefault((t.created_at - start) // 3600, []).append(t)
    total = sum(len(v) for v in counts.values())
    if not total:
        return []
    mean = total / hours
    out = []
    for h, ts in sorted(counts.items()):
        if len(ts) >= max(SPIKE_MIN, factor * mean):
            common: dict[str, int] = {}
            for t in ts:
                for w in set(words(t.title)):
                    common[w] = common.get(w, 0) + 1
            top = [w for w, n in sorted(common.items(), key=lambda x: (-x[1], x[0]))
                   if n >= 2][:5]
            out.append({"start": _iso(start + h * 3600), "end": _iso(start + (h + 1) * 3600),
                        "count": len(ts), "usual_per_hour": round(mean, 2), "common_words": top,
                        "keys": [t.key for t in ts][:20]})
    return out


def match_problems(problems: Sequence[Mapping[str, Any]], period: tuple[int, int],
                   context: Mapping[str, Any]) -> dict[str, Any]:
    """MATCHER: each problem's matching tickets, the flat list, and unmatched spikes.

    ``context``: scope (its settings and health skills), connection/app_settings (to reach the
    connectors), templates ({problem_id: [log templates]}), and optionally ``sources`` or
    ``embed`` (tests)."""
    from .settings import VigilSettings

    scope = context.get("scope") or {}
    settings = context.get("settings") or VigilSettings.from_dict(scope.get("settings") or {})
    im = settings.impact
    skills = list((scope.get("health_model") or {}).get("skills") or [])
    m = mapping_of(skills)
    templates = context.get("templates") or {}
    lo, hi = int(period[0]), int(period[1]) + int(im.follow_s)
    for p in problems:
        lo = min(lo, int(p["start"]))
        hi = max(hi, int(p["end"]) + int(im.follow_s))
    srcs = list(context.get("sources") or sources_for(context))
    if context.get("tickets") is not None:
        tickets, notes = list(context["tickets"]), list(context.get("ticket_notes") or [])
    else:
        tickets, notes = fetch(context, srcs, lo, hi, int(im.max_tickets))
    # A ticket about a restricted region never reaches an unrestricted run's report: not as a
    # match, a spike or an incident (enterprise review). The caller passes those regions.
    tickets = drop_restricted(tickets, context.get("restricted_regions") or (), m)
    from .redact import name_hashes, skill_names

    hashes = name_hashes([n for t in tickets for n in t.people()] + skill_names(skills))
    sims = (_similarities(context, problems, tickets, templates)
            if im.embedding_similarity else {})
    by_problem: dict[str, list[dict[str, Any]]] = {}
    matched: set[str] = set()
    for p in problems:
        phrases = signature_phrases(templates.get(p["id"]) or [])
        rows = []
        for t in tickets:
            got = score_ticket(t, p, m, phrases, int(im.follow_s),
                               similarity=sims.get((p["id"], t.key)), hashes=hashes)
            if got and got["score"] >= float(im.min_score):
                rows.append(got)
        rows.sort(key=lambda r: (-r["score"], r["created_at"] or "", r["key"]))
        if rows:
            by_problem[p["id"]] = rows
            matched |= {r["key"] for r in rows}
    flat = [{**r, "problem_id": pid} for pid, rows in by_problem.items() for r in rows]
    flat.sort(key=lambda r: (r["problem_id"], -r["score"], r["key"]))
    spikes = unmatched_spikes([t for t in tickets if t.key not in matched],
                              (int(period[0]), int(period[1])), float(im.spike_factor))
    ledger = []
    unresolved_scope = []
    # A ticket that matches no selected region is left out of the ledger (and counted) unless a
    # health skill says otherwise (``require_region: false``): a period's every Sev1/Sev2 is not
    # this review's, and an "Unassigned" row can name another team's or a restricted region.
    scoped = not any((s.get("investigate") or {}).get("tickets", {}).get("require_region") is False
                     for s in skills)
    regions = [r["key"] for r in scope.get("regions", [])]
    from .channels import HUMAN

    for t in tickets:
        if (t.severity not in (1, 2) and t.channel not in HUMAN) or not (period[0] <= t.created_at < period[1] or t.overlaps(*period)):
            continue
        matched_regions = [r for r in regions if _region_reason(t, [r], m)]
        if scoped and not matched_regions:
            unresolved_scope.append({"key": t.key, "provider": t.provider, "url": t.url,
                                     "severity": t.severity, "channel": t.channel,
                                     "created_at": _iso(t.created_at)})
            continue
        ledger.append({**t.stored(hashes), **t.evidence(hashes), "severity": t.severity, "channel": t.channel,
                       "regions": matched_regions, "started_at": _iso(t.started_at),
                       "ended_at": _iso(t.ended_at), "linked_tickets": t.related,
                       "metric_matches": [{"id": r["problem_id"], "reasons": r["reasons"]}
                                          for r in flat if (r["key"], r["provider"]) == (t.key, t.provider)]})
    if unresolved_scope:
        notes.append(f"{len(unresolved_scope)} tickets could not be assigned to a selected region")
    ledger.sort(key=lambda r: (r["severity"] or 99, r["created_at"], r["provider"], r["key"]))
    return {"incidents": ledger, "unresolved_scope": unresolved_scope, "tickets": flat, "by_problem": by_problem, "matched": len(matched),
            "seen": len(tickets), "unmatched_spikes": spikes,
            "sources": [getattr(s, "__name__", "source") for s in srcs],
            "embedding_similarity": bool(im.embedding_similarity and sims),
            **({"notes": notes} if notes else {})}


def drop_restricted(tickets: Sequence["Ticket"], private: Sequence[str], m: "TicketMap"
                    ) -> list["Ticket"]:
    """The tickets that name none of ``private`` (restricted regions' keys, display names and
    aliases), by the same matching as a region match."""
    private = [str(p) for p in private if p]
    if not private:
        return list(tickets)
    return [t for t in tickets if _region_reason(t, private, m) is None]


def restricted_regions(connection: Any, org_id: str) -> list[str]:
    """Every region in a restricted group, as keys and display names (what a ticket may say)."""
    from . import regions as rg

    hidden = {g["name"] for g in rg.list_groups(connection, org_id, may_see_restricted=True)
              if g["restricted"]}
    if not hidden:
        return []
    out: list[str] = []
    for r in rg.list_regions(connection, org_id, may_see_restricted=True):
        if hidden & set(r.get("groups") or []):
            out += [r["key"]] + ([r["display_name"]] if r.get("display_name") else [])
    return sorted(set(out))


def fetch(context: Mapping[str, Any], srcs: Sequence[Callable[..., list[Ticket]]], lo: int,
          hi: int, limit: int = 500) -> tuple[list[Ticket], list[str]]:
    """Tickets from every source in [lo, hi], de-duplicated, oldest first (and what failed)."""
    tickets: list[Ticket] = []
    notes: list[str] = []
    context = {**context, "source_notes": notes}
    for src in srcs:
        try:
            tickets += list(src(context, lo, hi))
        except Exception as error:  # noqa: BLE001 — one source that fails is named, not fatal
            notes.append(f"{getattr(src, '__name__', 'a ticket source')}: {str(error)[:160]}")
    seen: dict[tuple, Ticket] = {}
    # Native and delegated adapters may use different provider labels for one URL.
    def completeness(ticket):
        return (ticket.severity is not None, bool(ticket.cause or ticket.impact_text),
                bool(ticket.reference_ids), bool(ticket.mitigation))

    for t in tickets:
        key = ("url", t.url.rstrip("/")) if t.url else (t.provider, t.key)
        if key not in seen or completeness(t) > completeness(seen[key]):
            seen[key] = t
    ordered = sorted(seen.values(), key=lambda t: (t.severity or 99, t.created_at, t.key))
    if len(ordered) > limit:
        notes.append(f"Ticket limit retained {limit} of {len(ordered)} distinct tickets, highest severity first")
    return ordered[:int(limit)], notes


def _similarities(context: Mapping[str, Any], problems: Sequence[Mapping[str, Any]],
                  tickets: Sequence[Ticket], templates: Mapping[str, Any]
                  ) -> dict[tuple[str, str], float]:
    """Cosine between each problem's text and each ticket's title, through the project's
    governed embedding slot (budgeted and ledgered). Empty when no slot is set or it fails."""
    embed = context.get("embed")
    if embed is None:
        connection, app_settings = context.get("connection"), context.get("app_settings")
        project_id = str((context.get("scope") or {}).get("project_id") or "")
        if connection is None or not project_id:
            return {}
        try:
            from ..services.knowledge import embedding_slot
            from ..services.model_routing import project_embedder

            slot = embedding_slot.read(connection, project_id)
            if not slot:
                return {}
            embed = project_embedder(connection, app_settings, project_id, slot,
                                     ref="vigil.impact").embed
        except Exception:  # noqa: BLE001 — similarity is optional; matching goes on without it
            return {}
    ptexts = [" ".join([str(p.get("title") or ", ".join(p.get("services") or []))]
                       + [str(t.get("template")) for t in (templates.get(p["id"]) or [])[:3]])
              for p in problems]
    ttexts = [t.title for t in tickets]
    if not ptexts or not ttexts:
        return {}
    try:
        vecs = embed(ptexts + ttexts)
    except Exception:  # noqa: BLE001
        return {}
    pv, tv = vecs[:len(ptexts)], vecs[len(ptexts):]
    return {(p["id"], t.key): _cosine(a, b) for p, a in zip(problems, pv)
            for t, b in zip(tickets, tv)}


# ── sources ───────────────────────────────────────────────────────────────────────────────────

def sources_for(context: Mapping[str, Any]) -> list[Callable[..., list[Ticket]]]:
    out: list[Callable[..., list[Ticket]]] = list(SOURCES)
    if context.get("connection") is not None:
        out += [connector_tickets, servicenow_incidents]
        from . import incident_evidence
        for skill in (context.get("scope", {}).get("health_model") or {}).get("skills", []):
            config = (skill.get("investigate") or {}).get("tickets", {}).get("jira_mcp")
            if config:
                def read(ctx, start, end, config=config):
                    return incident_evidence.read(ctx, config, start, end)
                out.append(read)
    return out


def _ts(v: Any) -> Optional[int]:
    if not v:
        return None
    text = str(v).replace("Z", "+00:00")
    for parse in (datetime.fromisoformat,
                  lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S")):
        try:
            d = parse(text)
        except ValueError:
            continue
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    return None


def _explicit_severity(ticket):
    from .incident_evidence import severity
    value = getattr(ticket, "priority", "")
    return severity(value) if isinstance(value, str) and value.lower().startswith("sev") else None


def connector_tickets(context: Mapping[str, Any], start: int, end: int) -> list[Ticket]:
    """Tickets opened in [start, end] from every tickets connector of the Operations project.
    Jira is asked by creation time (JQL); the others report the time of their last change, so a
    ticket is kept when that falls in the window."""
    from ..connectors.tickets.registry import REGISTRY
    from ..connectors.tickets.service import connections_for

    connection = context["connection"]
    project_id = str((context.get("scope") or {}).get("project_id") or "")
    out: list[Ticket] = []
    for conn in connections_for(connection, project_id):
        adapter = REGISTRY.get(conn.provider)
        if adapter is None:
            continue
        filters: dict[str, Any] = {}
        if conn.provider == "jira":
            fmt = "%Y-%m-%d %H:%M"
            s = datetime.fromtimestamp(start, tz=timezone.utc).strftime(fmt)
            e = datetime.fromtimestamp(end, tz=timezone.utc).strftime(fmt)
            filters["jql"] = f'created >= "{s}" AND created <= "{e}"'
        cap = min(500, int(context["scope"].get("settings", {}).get("impact", {}).get("max_tickets", 500)))
        found = adapter.search(conn, "", None, filters, limit=cap)
        if len(found) >= cap:
            context.get("source_notes", []).append(f"{conn.provider} reached its search limit of {cap}")
        for t in found:
            at = _ts(getattr(t, "created_at", None)) or _ts(t.updated_at)
            if at is None or not start <= at <= end:
                continue
            out.append(Ticket(key=t.key, title=t.title, created_at=at, provider=t.provider,
                              url=t.url or "", labels=list(t.labels or []),
                              text=str(t.body_markdown or "")[:4000],
                              requester=str(t.reporter or ""),
                              severity=_explicit_severity(t)))
    return out


def servicenow_incidents(context: Mapping[str, Any], start: int, end: int) -> list[Ticket]:
    """ServiceNow incidents opened in [start, end], through the project's ServiceNow intake
    connection and its own client (credential resolved at use, never stored): number, short
    description, CMDB CI, category and location."""
    from sqlalchemy import text

    from ..connectors.intake.registry import REGISTRY as INTAKE
    from ..services.event_intake import to_intake_connection

    connection = context["connection"]
    project_id = str((context.get("scope") or {}).get("project_id") or "")
    rows = connection.execute(text(
        "SELECT * FROM intake_connections WHERE project_id = :p AND kind = 'servicenow' "
        "AND status = 'active'"), {"p": project_id}).mappings().all()
    if not rows:
        return []
    adapter = INTAKE.get("servicenow")
    fmt = "%Y-%m-%d %H:%M:%S"
    s = datetime.fromtimestamp(start, tz=timezone.utc).strftime(fmt)
    e = datetime.fromtimestamp(end, tz=timezone.utc).strftime(fmt)
    out: list[Ticket] = []
    for row in rows:
        conn = to_intake_connection(connection, context.get("app_settings"), dict(row))
        got = adapter._http(conn).get_json("/api/now/table/incident", params={
            "sysparm_query": f"opened_at>={s}^opened_at<={e}",
            "sysparm_fields": "number,short_description,opened_at,cmdb_ci,category,location,"
                              "description,caller_id,company",
            "sysparm_display_value": "true", "sysparm_limit": "500"}) or {}
        out += servicenow_rows(got.get("result") or [])
    return out


def servicenow_rows(rows: Sequence[Mapping[str, Any]]) -> list[Ticket]:
    out = []
    for r in rows:
        at = _ts(r.get("opened_at"))
        if at is None:
            continue

        def shown(v: Any) -> str:
            return str(v.get("display_value") if isinstance(v, Mapping) else v or "")

        out.append(Ticket(key=str(r.get("number") or ""),
                          title=str(r.get("short_description") or ""), created_at=at,
                          provider="servicenow",
                          ci=[shown(r.get("cmdb_ci"))] if shown(r.get("cmdb_ci")) else [],
                          labels=[shown(r.get("category"))] if shown(r.get("category")) else [],
                          region=shown(r.get("location")),
                          text=str(r.get("description") or "")[:4000],
                          requester=shown(r.get("caller_id")), customer=shown(r.get("company"))))
    return out


MATCHER = match_problems
