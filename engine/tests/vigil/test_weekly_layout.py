from urllib.parse import parse_qs, urlsplit

from boss_engine.vigil import incident_evidence, report_links, weekly_incidents
from boss_engine.vigil.render import weekly


def test_window_uses_original_panel_time_range_and_provider_region():
    row = {"signal": "requests", "region": "west", "start_ts": 101, "end_ts": 117}
    doc = {"problems": {"new": [{"findings": [row]}], "ongoing": [], "recurring": []},
           "appendix": {"inconclusive": [], "rejected": []}, "pattern_shifts": [],
           "threshold_breaches": {"breaches": [], "spikes": []}}
    scope = {"dashboard": {"url": "https://graphs.example/d/id/service", "regions": {"west": "w"},
                           "org": 7, "variables": {"interval": "5m"}},
             "signals": [{"id": "requests", "panel_id": 23}], "region_variable": "site"}
    report_links.attach(doc, scope)
    assert parse_qs(urlsplit(row["grafana_url"]).query) == {
        "viewPanel": ["23"], "from": ["101000"], "to": ["117000"], "var-site": ["w"],
        "orgId": ["7"], "var-interval": ["5m"]}
    assert not report_links.valid_base("https://user@graphs.example")
    assert not report_links.valid_base("https://graphs.example/x?token=sensitive")


def test_triage_does_not_promote_ambiguous_traffic_or_filing_evidence():
    assert weekly_incidents.traffic_driver("Timeouts were caused by a spike in incoming requests.")
    assert weekly_incidents.traffic_driver("A high incoming rate overwhelmed the listener.")
    assert not weekly_incidents.traffic_driver("No evidence that high traffic caused errors.")
    assert not weekly_incidents.traffic_driver("Traffic was high during the incident.")
    assert weekly_incidents.filing_channel("Impact to customers", "") == "Unclassified"
    # No org vocabulary ships: description markers are the org's own config, empty by default.
    assert weekly_incidents.filing_channel("*Alarm URL*: alert\n*Alarm status*: firing", "") == "Unclassified"
    markers = {"alarm_markers": [r"^\*?alarm url\*?\s*:"],
               "support_case_phrases": [r"^\s*we are experiencing (?:users?|customers?)\b"]}
    assert weekly_incidents.filing_channel("*Alarm URL*: alert\n*Alarm status*: firing", "",
                                           config=markers) == "Alarm-filed"
    assert weekly_incidents.filing_channel("We are experiencing users disconnects", "",
                                           config=markers) == "Support case"


def test_upstream_membership_requires_direction_and_scoped_evidence(monkeypatch):
    from boss_engine.vigil.impact import Ticket
    site = "https://tickets.example"
    cfg = {"site": site, "server_id": "issues", "projects": ["APP"], "upstream_projects": ["OPS"],
           "service_names": ["Data plane"], "fields": {"causing_service": "owner"}}
    scope = {"period": {"start": 10, "end": 50}, "regions": [{"key": "west"}],
             "health_model": {"skills": [{"investigate": {"tickets": {"jira_mcp": cfg, "require_region": True}}}]}}
    data = {"created": "2030-01-01T00:00:00Z", "summary": "west", "owner": [{"value": "Data plane"}]}
    caused = incident_evidence.from_jira({"key": "OPS-2", "fields": data}, {**cfg, "projects": ["OPS"]})
    issues = [Ticket("OPS-1", "[NET-123] An outage", 20), caused, Ticket("OPS-3", "west data plane mentioned", 30)]
    monkeypatch.setattr(incident_evidence, "read", lambda *args: issues)
    ticket = Ticket("APP-7", "west issue", 20, provider=site, cause="Caused by NET-123")
    review = weekly_incidents.attributed_upstream({}, scope, [ticket], [])
    assert [(t["key"], t["roles"]) for t in review["rows"]] == [
        ("OPS-1", ["Service impacted"]), ("OPS-2", ["Service caused"])]
    assert "OPS-3" not in weekly.upstream({"upstream_review": review})


def test_metric_rollup_preserves_regional_snapshots_and_story():
    def problem(fid, region, severity):
        finding = {"id": fid, "signal": "work-queue", "region": region,
                   "severity": severity, "verdict": "confirmed"}
        return {"id": fid, "findings": [finding], "sparkline": {"signal": "work-queue"}}
    doc = {"period": {"start": "a", "end": "z"},
           "problems": {"new": [problem("f1", "west", 90), problem("f2", "east", 70)],
                        "ongoing": [], "recurring": []}}
    page = weekly.findings(doc, snapshot=lambda p: "<b>Snapshot " + p["id"] + "</b>")
    assert page.count("work-queue</h3>") == 1
    assert "Critical</span>" in page and "east, west" in page
    assert page.count("Snapshot f1") == page.count("Snapshot f2") == 1
    assert "Finding details" not in weekly.navigation()


def test_weekly_comparison_distinguishes_short_and_distributed_excursions():
    t = {"current": 10, "previous": 2, "grafana_url": "https://graphs.example/week",
         "excursion_url": "https://graphs.example/event", "excursion_days": 1, "excursion_slots": 1}
    text, link = weekly.trend_reading(t)
    assert "Only one" in text and "/event" in link and "/week" not in link
    del t["excursion_url"]
    text, link = weekly.trend_reading({**t, "excursion_days": 4, "excursion_slots": 33})
    assert "4 of 7 days" in text and "/week" in link
    old = {k: v for k, v in t.items() if not k.startswith("excursion")}
    assert "duration of the change is unknown" in weekly.trend_reading(old)[0]


def test_sev2_groups_alarm_filings_keeps_unmatched_ticket_and_regional_context():
    base = {"channel": "Alarm-filed", "severity": 2, "regions": ["west"], "created_at": "2025-01-04",
            "title": "queue alarm", "alarm_checks": [{"rule": "Queue full", "region": "west",
            "entity_label": "queue", "status": "observed", "positive_entities": 4,
            "grafana_url": "https://graphs.example/alarm"}]}
    rows = [{**base, "key": "OPS-1"}, {**base, "key": "OPS-2"}, {**base, "key": "OPS-3",
            "alarm_checks": [], "title": "Client reported lag", "regional_dashboards": [
                {"region": "west", "url": "https://graphs.example/region"}]}]
    page = weekly.sev2({"period": {"start": "2025-01-01", "end": "2025-01-08"}, "incidents": rows})
    assert page.count("Queue full (2)</h3>") == 1
    assert "OPS-1" in page and "OPS-2" in page and "OPS-3" in page
    assert "/alarm" in page and "No matching metric" in page and "/region" in page


def test_customer_evidence_needs_a_filing_a_symptom_and_a_measured_resource():
    from boss_engine.vigil.customer_evidence import correlations

    match = {"rule": "Queue saturated", "region": "west", "nearby_entities": 1,
             "grafana_url": "https://graphs.example/d/test?from=1&to=2"}
    incident = {"key": "APP-1", "channel": "Manual", "reported_impact": "Clients lost connections.",
                "created_at": "2030-01-01T00:00:00Z", "entity_matches": [match]}
    for change in ({"channel": "Alarm-filed"}, {"channel": "Unclassified"},
                   {"reported_impact": "No customer impact"}, {"entity_matches": []},
                   {"entity_matches": [{**match, "nearby_entities": 0}]}):
        assert correlations({"incidents": [{**incident, **change}]}) == []
    for channel in ("Support case", "Manual"):
        case, = correlations({"incidents": [{**incident, "channel": channel}]})
        assert case["measurements"][0]["metric"] == "Queue saturated"
        assert "ticket filing" in case["measurements"][0]["timing"]
    assert weekly_incidents.filing_channel("Customer reported disconnects", "Alarm", "3-123456") == "Alarm-filed"
    assert weekly_incidents.filing_channel("Alarm URL: pasted", "Human") == "Manual"
    assert weekly_incidents.filing_channel("", "Desk", "3-123456") == "Support case"
    # The org maps its own channel names; a support case number by its own pattern only.
    own = {"values": {"support_case": ["desk"]}, "support_case_pattern": r"\bCASE-(\d{4,})\b"}
    assert weekly_incidents.filing_channel("", "Desk", "", config=own) == "Support case"
    from boss_engine.vigil import channels
    assert channels.support_case_number("see CASE-123456 for details", own) == "123456"
    assert channels.support_case_number("see SR 3-123456", {}) == ""


def test_score_navigation_for_large_fleet_targets_regional_evidence():
    from html.parser import HTMLParser
    from .test_p1_threshold_report import _doc
    from boss_engine.vigil.render import html

    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids = []
            self.refs = []

        def handle_starttag(self, tag, attributes):
            data = dict(attributes)
            if "id" in data:
                self.ids.append(data["id"])
            if data.get("href", "").startswith("#"):
                self.refs.append(data["href"][1:])

    doc = _doc([])
    doc["regions"] = [dict(region=f"site-{i}", tier=1, score=70, grade="Watch",
                           availability=None, why=["Latency increased"]) for i in range(60)]
    ticket = {"severity": 2, "key": "SVC-1", "provider": "example", "regions": ["site-3"],
              "created_at": doc["period"]["start"], "title": "Slow responses"}
    doc["incidents"] = [ticket]
    markup = html.render(doc)
    links = Links()
    links.feed(markup)
    assert links.ids.index("scores") < links.ids.index("anomalies")
    assert not set(links.refs) - set(links.ids)
    assert len(set(links.ids)) == len(links.ids)
    assert "51–60" in markup and "Customer impact linked to anomalies" not in markup
    assert f'href="#{weekly.anchor("filing", "example", "SVC-1")}">70</a>' in markup


def test_report_links_cap_variables_and_length():
    row = {"signal": "requests", "region": "west", "start_ts": 101, "end_ts": 117}
    doc = {"problems": {"new": [{"findings": [row]}], "ongoing": [], "recurring": []},
           "appendix": {"inconclusive": [], "rejected": []}, "pattern_shifts": [],
           "threshold_breaches": {"breaches": [], "spikes": []}}
    many = {f"v{i:03d}": "x" for i in range(200)}
    scope = {"dashboard": {"url": "https://graphs.example/d/id/s", "variables": many},
             "signals": [{"id": "requests", "panel_id": 23}]}
    report_links.attach(doc, scope)
    params = parse_qs(urlsplit(row["grafana_url"]).query)
    assert len([k for k in params if k.startswith("var-")]) == report_links.MAX_VARIABLES
    long = {"v": "y" * 5000}
    row2 = dict(row)
    doc["problems"]["new"][0]["findings"] = [row2]
    report_links.attach(doc, {**scope, "dashboard": {**scope["dashboard"], "variables": long}})
    assert row2.get("grafana_url") is None


def test_markdown_is_markdown_and_confluence_is_storage_format():
    import re as _re

    from boss_engine.vigil.render import confluence, markdown
    from .test_p1_threshold_report import _doc, _finding

    doc = _doc([_finding("f2", 2, "ap-south-1", 5 * 86400, 5400, 2.4, 1.0)])
    base = {"channel": "Alarm-filed", "severity": 2, "regions": ["ap-south-1"],
            "created_at": doc["period"]["start"], "title": "queue alarm", "provider": "t",
            "alarm_checks": [{"rule": "Queue full", "region": "ap-south-1",
                              "entity_label": "queue", "status": "observed",
                              "positive_entities": 4, "grafana_url": "https://g.example/a"}]}
    doc["incidents"] = [{**base, "key": "OPS-1"}, {**base, "key": "OPS-2"}]
    md = markdown.render(doc)
    assert not _re.search(r"</?(?:p|div|table|tr|td|th|h\d|span|details|summary|article|meter|"
                          r"section|nav|small|br|ul|li|a)\b", md), md[:2000]
    assert "## Weekly Sev2 triage" in md and "| " in md
    xml = confluence.render(doc)
    for bad in ("<meter", "<article", "<span id", "<details", "<summary", "<nav", "<section",
                "<div"):
        assert bad not in xml, bad
    assert 'ac:name="anchor"' in xml or 'ac:name="expand"' in xml


def test_ticket_and_metric_text_never_comes_out_live_in_markdown():
    """Review: ticket text is data. A script tag, a javascript: link and an image stay text, and
    a URL with a ")" in it keeps its link whole."""
    from boss_engine.vigil.render.convert import to_markdown

    payloads = ("<script>alert(1)</script>", "[click](javascript:alert(1))",
                "![x](https://evil.example/p.png)")
    html = "".join(f"<p>{weekly.e(p)}</p>" for p in payloads)
    html += '<p><a href="https://g.example/d/x?q=(a)b)">panel</a> <a href="javascript:alert(1)">no</a></p>'
    md = to_markdown(html)
    assert "<script>" not in md and "\\<script\\>" in md
    assert "](javascript" not in md and "\\[click\\]\\(javascript:alert\\(1\\)\\)" in md
    assert "![x](" not in md and "\\!\\[x\\]" in md
    assert "[panel](<https://g.example/d/x?q=%28a%29b%29>)" in md
    assert "[no]" in md and "javascript:alert(1))" not in md.replace("\\", "")[-40:]


def test_org_patterns_are_bounded_and_a_bad_one_never_runs():
    from boss_engine.vigil import channels

    long = "a" * (channels.MAX_PATTERN + 1)
    bad = {"alarm_markers": ["(unclosed", long], "support_case_pattern": "(["}
    # Rejected at validation, and skipped (never raised, never run) at classification.
    import pytest as _pt

    with _pt.raises(ValueError):
        channels.validate(bad)
    assert channels.classify("anything", "", config=bad) == "Unclassified"
    assert channels.support_case_number("CASE-123456", bad) == ""
    # A field is matched on its first MAX_INPUT characters only (a timeout-free bound).
    far = "x" * (channels.MAX_INPUT + 10) + "ALARM"
    assert channels.classify(far, "", config={"alarm_markers": ["ALARM"]}) == "Unclassified"
    assert channels.classify("ALARM fired", "", config={"alarm_markers": ["ALARM"]}) == "Alarm-filed"


def test_absent_ticket_inventory_is_not_a_zero_count():
    doc = {"period": {"start": "a", "end": "z"}, "incidents": []}
    assert "Sev2 count unavailable" in weekly.sev2(doc)
    assert "<meter" not in weekly.sev2(doc)
    doc["ticket_coverage"] = {"severity_search_complete": True}
    assert "0 scoped Sev2 filings" in weekly.sev2(doc)


def test_a_daily_means_sparkline_draws_gaps_and_lone_days_never_blank():
    """Review: a week's daily means with missing days (None) is drawn with gaps (the line
    breaks), and a day with data between two without is a dot: never a blank chart, never a
    drop to zero."""
    from boss_engine.vigil.render.sparkline import svg

    gappy = svg(list(range(7)), [1.0, None, 2.0, 3.0, None, None, 2.5], width=170, height=42)
    assert gappy.count("<polyline") == 1 and gappy.count('class="spark-dot"') == 2
    assert "no data" not in gappy
    sparse = svg(list(range(7)), [None, 2.0, None, 3.0, None, 4.0, None], width=170, height=42)
    assert sparse.count('class="spark-dot"') == 3 and "no data" not in sparse
    assert "no data" in svg(list(range(7)), [None] * 7)
