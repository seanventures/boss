"""Evidence-backed interpretation of a weekly run by the configured Vigil RCA agent."""
from datetime import datetime, timezone

from . import jobs
from .agents import AgentError

FIELDS = ("executive_summary", "stories")
ASK = """Write the service team's weekly anomaly review for its on-call handoff. Analyse the supplied
evidence yourself. Do not use a prior report, run commands, change systems or invent evidence.
Prioritise customer symptoms and material new behaviour. Group repeat alarm-filed tickets
describing the same event. Distinguish different mechanisms within a region. Include consequential unexplained
metric changes even without a ticket. Do not treat temporal overlap as a cause, a weekly count as
concurrent customers, a signal name as proof of impact, or a mitigation plan as proof of recovery.
A dashboard threshold alone belongs in the annotations unless evidence adds operational meaning.
Write a short executive_summary and an array of stories in priority order. Each story must have:
title, observed (region, UTC window, measured change/baseline, units where known), impact (who
experienced what and the evidence limit), cause (mechanism, source and competing explanations
where relevant), recovery (action taken and what verifies recovery or remains unknown),
next_check (specific operator action, which signal/interval or record to inspect, and what result
would support or rule out the hypothesis), confidence (ticket-reported, corroborated, or unresolved),
and refs (an array of exact evidence IDs from the supplied packet). Use plain English, specific
numbers and short paragraphs. Each claim must be supported by its cited evidence; cite both
sources when correlating. For customer attribution use only Manual or Support case filings with a
reported symptom and matching measured behavior. Alarm-filed tickets document alarm activity. Distinguish
the time of a filing from symptom onset and subsequent samples from preceding samples. Avoid tables within the JSON, links in prose, raw identifiers for
customers/hosts, and boilerplate advice. Summarize material limitations. Return only JSON."""


def kg_terms(doc):
    """The report's own signals and regions: what the weekly review may read in the graph."""
    terms = {str(r.get("region") or r.get("key") or "") for r in doc.get("regions") or []
             if isinstance(r, dict)}
    for kind in ("new", "ongoing", "recurring"):
        for p in (doc.get("problems") or {}).get(kind) or []:
            terms |= {str(x) for x in (p.get("signals") or []) + (p.get("regions") or [])
                      + (p.get("services") or [])}
    return sorted(t for t in terms if t)


#: How much of each evidence family the review is given. ``full`` is the first try; ``small``
#: is the one retry after a review that failed (the egress DP tasks: 46 problems, 420 records,
#: 184 KB, and the CLI engine timed out after 240 s on its one turn). What is left out is
#: COUNTED in the packet's summary (``omitted``), never silently dropped.
LIMITS = {
    "full": {"problems": 15, "findings": 60, "events": 40, "trends": 60, "tickets": 40,
             "upstream": 20, "changes": 20, "bytes": 80_000},
    "small": {"problems": 6, "findings": 25, "events": 15, "trends": 20, "tickets": 15,
              "upstream": 8, "changes": 10, "bytes": 40_000},
}


def _problems_by_severity(doc):
    probs = doc["problems"]
    allp = [p for kind in ("new", "ongoing", "recurring") for p in probs.get(kind) or []]
    return sorted(allp, key=lambda p: (-int(p.get("severity") or 0), str(p.get("id"))))


def omitted(doc, size="full"):
    """What a packet of ``size`` leaves out, counted (the model is told; the report says so)."""
    lim = LIMITS[size]
    probs = _problems_by_severity(doc)
    trends = doc.get("weekly_trends") or []
    out = {"problems": max(0, len(probs) - lim["problems"]),
           "trends": max(0, len(trends) - lim["trends"]),
           "events": max(0, len(doc.get("observed_events") or []) - lim["events"]),
           "tickets": max(0, len(doc.get("incidents") or []) - lim["tickets"])}
    return {k: v for k, v in out.items() if v}


def packet(doc, size="full"):
    """Bound each evidence family separately; references resolve only to artifacts of this run.
    It holds only this run's report, so in an unrestricted run no restricted region or ticket
    reaches the model (impact.drop_restricted removed them before the report was built).

    BOUNDED BY ``size`` (``LIMITS``): the most severe problems and their findings first, the
    largest weekly changes first, then each family capped, and the whole cut back to its byte
    budget, least important family first."""
    lim = LIMITS[size]
    rows = {}
    def add(key, row, names, url=None):
        item = {k: row[k] for k in names if row.get(k) not in (None, "", [], {})}
        if url:
            item["url"] = url
        rows[key] = item

    top = _problems_by_severity(doc)[:lim["problems"]]
    for problem in top:
        card = problem.get("root_cause")
        if isinstance(card, dict) and card.get("cause"):
            add("rca/" + str(problem["id"]), card, ("cause", "first_failure", "impact",
                "confidence", "suggested_fix", "status"))
    thresholds = doc.get("threshold_breaches") or {}
    # Sev lines crossed first, then the top problems' findings (most severe problem first).
    findings = list(thresholds.get("breaches", []))
    findings.extend(f for p in top for f in p["findings"])
    findings.extend(thresholds.get("spikes", []))
    findings.extend(doc.get("pattern_shifts", []))
    by_id = {}
    for f in findings:
        if f.get("id"):
            by_id.setdefault(f["id"], {}).update(f)
    for f in list(by_id.values())[:lim["findings"]]:
        add("finding/" + str(f["id"]), f, ("signal", "signal_title", "region", "start", "end", "kind",
            "verdict", "observed", "expected", "peak", "peak_at", "line", "unit", "duration_s"),
            f.get("grafana_url"))
    for i, row in enumerate(doc.get("observed_events", [])[:lim["events"]]):
        add(f"event/{i+1}", row, ("region", "signal_title", "positive_buckets", "first_ts",
                                  "last_ts", "peak", "peak_ts"), row.get("grafana_url"))
    trends = list(enumerate(doc.get("weekly_trends", []), start=1))
    # The largest changes first (days out of range, then the size of the change); each keeps
    # its own number, so a reference reads the same whatever was left out.
    trends.sort(key=lambda it: (-int(it[1].get("excursion_days") or 0),
                                -abs(float(it[1].get("change_pct") or 0)), it[0]))
    for n, t in trends[:lim["trends"]]:
        i = n - 1
        add(f"trend/{i+1}", t, ("signal", "signal_title", "region", "current", "previous", "unit", "coverage",
                                "change_pct", "excursion_days", "excursion_slots", "excursion_first", "excursion_last"),
            t.get("excursion_url") or t.get("grafana_url"))
        for bound, value, baseline in (("peak", "highest_series_sample", "previous_series_max"),
                                       ("trough", "lowest_series_sample", "previous_series_min")):
            if t.get(bound + "_ts") is not None:
                when = datetime.fromtimestamp(t[bound + "_ts"], timezone.utc).isoformat()
                add(f"trend/{i+1}/{bound}", {**t, "start": when},
                    ("signal_title", "region", "unit", "series", "start", value, baseline),
                    t.get(bound + "_url"))
    incidents = sorted(doc.get("incidents", []), key=lambda t: (
        not t.get("reported_impact"), not t.get("reported_cause"), t.get("severity") or 9, t["key"]))
    for t in incidents[:lim["tickets"]]:
        add("ticket/" + t["key"], t, ("title", "regions", "created_at", "started_at", "ended_at",
            "reported_impact", "reported_cause", "mitigation", "metric_matches", "channel"), t.get("url"))
        for name in ("alarm_checks", "entity_matches", "window_evidence"):
            if t.get(name):
                rows["ticket/" + t["key"]][name] = [{k: v for k, v in item.items() if k != "grafana_url"}
                                                  for item in t[name][:3]]
    for t in (doc.get("upstream_review") or {}).get("rows", [])[:lim["upstream"]]:
        add("upstream/" + t["key"], t, ("title", "regions", "roles", "support", "created_at"), t.get("url"))
    for i, change in enumerate(doc.get("changes", [])[:lim["changes"]]):
        add(f"change/{i+1}", change, ("at", "title", "service", "region", "kind"), change.get("url"))
    for c in doc.get("appendix", {}).get("coverage", []):
        rows["coverage/" + c["region"]] = {"signals": c.get("signals"), "failed": len(c.get("signals_failed") or []),
                                           "collected_series": c.get("series"), "skipped_series": len(c.get("skipped") or [])}
    return _within(rows, lim["bytes"])


#: What is cut first when a packet is still over its byte budget (least important first).
_CUT_ORDER = ("upstream/", "event/", "trend/", "ticket/", "change/", "finding/")


def _within(rows, budget):
    import json as _json

    def size():
        return len(_json.dumps(rows, default=str))

    for prefix in _CUT_ORDER:
        if size() <= budget:
            break
        keys = [k for k in rows if k.startswith(prefix)]
        while keys and size() > budget:
            rows.pop(keys.pop())
    return rows


def source(ref, record):
    label = ref.split("/", 1)[1]
    if record.get("signal_title") or record.get("signal"):
        label = " · ".join(str(part) for part in (record.get("region"),
                            record.get("signal_title") or record.get("signal"), record.get("start")) if part)
    return {"ref": ref, "label": label, "url": record.get("url", "")}


STORY_FIELDS = ("title", "observed", "impact", "cause", "recovery", "next_check", "confidence")
CONFIDENCE = ("ticket-reported", "corroborated", "unresolved")


#: How deep and how long a story field the model answered as an object may be read.
TEXT_DEPTH = 3
TEXT_CHARS = 1500


def _text(value, depth=0):
    """A story field as text: a model sometimes answers a field as an object (``{"region": ...,
    "window_utc": ...}``) or a list; its parts are joined, never the story thrown away. At most
    ``TEXT_DEPTH`` levels deep and ``TEXT_CHARS`` long."""
    if depth > TEXT_DEPTH:
        return ""
    if isinstance(value, str):
        out = value.strip()
    elif isinstance(value, dict):
        out = "; ".join(f"{str(k).replace('_', ' ')}: {t}" for k, v in list(value.items())[:20]
                        if (t := _text(v, depth + 1)))
    elif isinstance(value, (list, tuple)):
        out = "; ".join(t for t in (_text(v, depth + 1) for v in list(value)[:20]) if t)
    elif value is None:
        out = ""
    else:
        out = str(value).strip()
    return out[:TEXT_CHARS]


def _base_ref(ref, records):
    """An evidence id the packet holds: as given, or its record when the model cited a part of
    it (``trend/8/peak`` -> ``trend/8``)."""
    if not isinstance(ref, str):
        return None
    if ref in records:
        return ref
    parts = ref.split("/")
    for n in range(len(parts) - 1, 1, -1):
        if "/".join(parts[:n]) in records:
            return "/".join(parts[:n])
    return None


def check_story(story, records):
    """(the story cleaned, or None, and why it was dropped)."""
    from .redact import line

    if not isinstance(story, dict):
        return None, "not an object"
    missing = [k for k in STORY_FIELDS if not _text(story.get(k))]
    if missing:
        return None, "missing " + ", ".join(missing)
    confidence = _text(story.get("confidence")).lower()
    if confidence not in CONFIDENCE:
        return None, f"confidence {confidence[:40]!r} is not one of {', '.join(CONFIDENCE)}"
    raw = story.get("refs") if isinstance(story.get("refs"), list) else []
    resolved = [(x, _base_ref(x, records)) for x in raw]
    unknown = [str(x)[:60] for x, r in resolved if r is None]
    if unknown:
        # AN INVENTED REFERENCE DROPS THE STORY (#571 review): a claim must rest only on
        # evidence the packet holds; one real reference beside made-up ones is not enough.
        return None, "cites evidence the packet does not hold: " + ", ".join(unknown[:5])
    refs = [r for _x, r in resolved]
    if not refs:
        return None, "no evidence reference the packet holds"
    clean = {k: line(_text(story[k])) for k in STORY_FIELDS if k != "confidence"}
    return {**clean, "confidence": confidence,
            "sources": [source(k, records[k]) for k in dict.fromkeys(refs)]}, ""


def validated(answer, records):
    """The weekly review the report shows. A story the model got wrong is DROPPED WITH ITS
    REASON, never the whole review (egress LB DP: one story answered fields as objects and cited
    ``trend/8/peak``, and every story was lost): ``completed`` when every story holds,
    ``partial`` when some do (the report lists what was dropped and why), ``incomplete`` only
    when none does — with the reasons."""
    from .redact import line
    result = {"engine": answer.engine, "model": answer.model, "agent_run_id": answer.agent_run_id,
              "tokens": answer.prompt_tokens + answer.completion_tokens, "usd": answer.cost_usd}
    if answer.engine == "scripted":
        return {**result, "status": "simulated", "reason": "The scripted test engine ran. A live model review is still needed."}
    stories = answer.fields.get("stories")
    summary = _text(answer.fields.get("executive_summary"))
    if answer.status != "completed" or not isinstance(stories, list) or not stories or not summary:
        why = answer.reason or ("the agent run ended " + str(answer.status) if answer.status != "completed"
                                else "the model returned no summary or no stories")
        return {**result, "status": "incomplete",
                "reason": line(f"The weekly review is incomplete: {why}.")[:300]}
    clean, dropped = [], []
    for i, story in enumerate(stories):
        got, why = check_story(story, records)
        if got is None:
            title = _text(story.get("title")) if isinstance(story, dict) else ""
            dropped.append({"story": i + 1, "title": line(title)[:160], "why": why})
        else:
            clean.append(got)
    if not clean:
        return {**result, "status": "incomplete", "dropped": dropped,
                "reason": line("The weekly review is incomplete: no story could be used ("
                               + "; ".join(f"story {d['story']}: {d['why']}" for d in dropped)
                               + ").")[:300]}
    out = {**result, "status": "completed" if not dropped else "partial",
           "summary": line(summary), "stories": clean}
    if dropped:
        out["dropped"] = dropped
        out["reason"] = (f"{len(dropped)} of {len(stories)} stories were left out: "
                         + "; ".join(f"story {d['story']} ({d['title'] or 'untitled'}): {d['why']}"
                                     for d in dropped))[:500]
    return out


def _facts(doc, records, size):
    return {"period": doc["period"], "findings": {
        "records": {k: {n: v for n, v in row.items() if n != "url"} for k, row in records.items()},
        "omitted": omitted(doc, size),
        "reverse_ticket_counts": doc.get("ticket_validation", {}).get("counts", {}),
        "coverage_notes": [*(doc.get("ticket_coverage") or {}).get("notes", []),
                           *(doc.get("upstream_review") or {}).get("notes", [])],
        "scope": ("Selected findings and incident excerpts: the most severe problems and the "
                  "largest changes. 'omitted' counts what was left out; an omitted record does "
                  "not establish absence.")}}


def _failed(review):
    """A review that did not produce stories because the RUN failed or answered nothing usable
    (a timeout, an engine error, no stories) — worth one smaller retry."""
    return review.get("status") == "incomplete" and not review.get("dropped")


def _why_failed(connection, project, key, review):
    row = jobs.find(connection, project, key) or {}
    err = str(row.get("error") or "").strip()
    return (err or str(review.get("reason") or "")).replace("\n", " ")[:240]


def generate(connection, app_settings, project, run_id, doc, rc):
    """The weekly review: one agent run on the full (bounded) packet; if that run FAILS (a
    timeout, an engine error, no usable stories), ONE retry on the small packet; then the
    review, or why there is none — never silent (egress DP: 46 problems, the CLI timed out at
    240 s, and the report said only "the agent run ended 'failed'")."""
    from ..services.workflow_capability_runner import CapabilityWaitError
    from .rootcause import ESTIMATE_USD
    import json as _json

    full, small = packet(doc, "full"), packet(doc, "small")
    if not any(not k.startswith("coverage/") for k in full):
        return {"status": "unavailable", "reason": "No metric or ticket evidence was collected for the weekly review."}
    # Its own key family (":weekly:"), so its spend is its own step's in the run's cost
    # breakdown; it shares the root-cause budget (spent_on both).
    attempts = ((run_id + ":weekly:review", full, "full"),
                (run_id + ":weekly:review:small", small, "small"))
    said = []
    for key, records, size in attempts:
        state = jobs.state(connection, project, key, FIELDS)
        if state["status"] == "ended":
            review = validated(state["answer"], records)
            review["packet"] = {"size": size, "records": len(records),
                                "bytes": len(_json.dumps(records, default=str)),
                                "omitted": omitted(doc, size)}
            if not _failed(review):
                if said:
                    review["retried"] = "; ".join(said)
                return review
            said.append(f"the {size} review ({len(records)} records, "
                        f"{review['packet']['bytes'] // 1000} KB) failed: "
                        f"{_why_failed(connection, project, key, review)}")
            continue
        if state["status"] == "none":
            spent = (jobs.spent_on(connection, project, run_id + ":rc:")["usd"]
                     + jobs.spent_on(connection, project, run_id + ":weekly:")["usd"])
            if spent + ESTIMATE_USD > rc.budget_usd:
                why = "The configured RCA budget cannot admit the weekly review."
                if said:
                    why = (f"The weekly review is incomplete: {'; '.join(said)}; no retry: "
                           "the RCA budget cannot admit one.")
                return {"status": "unavailable" if not said else "incomplete", "reason": why[:500]}
            try:
                jobs.admit(connection, app_settings, project, key=key, role="root_cause",
                           engine=rc.engine, model=rc.model, ask=ASK,
                           facts=_facts(doc, records, size), produces=FIELDS, max_steps=2,
                           kg_scope=kg_terms(doc))
            except jobs.EngineBusy:
                pass
            except AgentError as error:
                return {"status": "unavailable", "reason": str(error)[:300]}
        raise CapabilityWaitError("Waiting for Vigil's weekly evidence review"
                                  + (" (a smaller retry)" if said else ""),
                                  wait_seconds=jobs.WAIT_SECONDS, kind="agent_run")
    from .redact import line

    return {"status": "incomplete",
            "reason": line("The weekly review is incomplete: " + "; ".join(said) + ".")[:500]}
