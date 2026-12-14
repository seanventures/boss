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
    assert weekly_incidents.filing_channel("*Alarm URL*: alert\n*Alarm status*: firing", "") == "Autocut"
    assert weekly_incidents.filing_channel("We are experiencing users disconnects", "") == "Customer-reported"


def test_noc_membership_requires_direction_and_scoped_evidence(monkeypatch):
    from boss_engine.vigil.impact import Ticket
    site = "https://tickets.example"
    cfg = {"site": site, "server_id": "issues", "projects": ["APP"], "noc_projects": ["OPS"],
           "service_names": ["Payments"], "fields": {"causing_service": "owner"}}
    scope = {"period": {"start": 10, "end": 50}, "regions": [{"key": "west"}],
             "health_model": {"skills": [{"investigate": {"tickets": {"jira_mcp": cfg, "require_region": True}}}]}}
    data = {"created": "2030-01-01T00:00:00Z", "summary": "west", "owner": [{"value": "Payments"}]}
    caused = incident_evidence.from_jira({"key": "OPS-2", "fields": data}, {**cfg, "projects": ["OPS"]})
    issues = [Ticket("OPS-1", "[NET-123] An outage", 20), caused, Ticket("OPS-3", "west Payments mentioned", 30)]
    monkeypatch.setattr(incident_evidence, "read", lambda *args: issues)
    ticket = Ticket("APP-7", "west issue", 20, provider=site, cause="Caused by NET-123")
    review = weekly_incidents.attributed_nocs({}, scope, [ticket], [])
    assert [(t["key"], t["roles"]) for t in review["rows"]] == [
        ("OPS-1", ["Service impacted"]), ("OPS-2", ["Service caused"])]
    assert "OPS-3" not in weekly.nocs({"noc_review": review})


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
    base = {"channel": "Autocut", "severity": 2, "regions": ["west"], "created_at": "2025-01-04",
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
    for change in ({"channel": "Autocut"}, {"channel": "Customer-reported"},
                   {"reported_impact": "No customer impact"}, {"entity_matches": []},
                   {"entity_matches": [{**match, "nearby_entities": 0}]}):
        assert correlations({"incidents": [{**incident, **change}]}) == []
    for channel in ("MOS", "Manual"):
        case, = correlations({"incidents": [{**incident, "channel": channel}]})
        assert case["measurements"][0]["metric"] == "Queue saturated"
        assert "ticket filing" in case["measurements"][0]["timing"]
    assert weekly_incidents.filing_channel("Customer reported disconnects", "Autocut", "3-123456") == "Autocut"
    assert weekly_incidents.filing_channel("Alarm URL: pasted", "Human") == "Manual"
    assert weekly_incidents.filing_channel("", "Human", "3-123456") == "MOS"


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
