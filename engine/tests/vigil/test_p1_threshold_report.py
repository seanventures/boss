"""Operation Vigil P1 (DESIGN-team-packs §6): the report's ``threshold_breaches`` section, right
after the KPI block in every renderer, and the Sev2/Sev3 lines on sparklines. Findings come
from S2's threshold detector in its shape: ``kind=threshold``, ``sev`` 2|3, ``line``,
``duration_s``, ``peak``."""
from __future__ import annotations

from boss_engine.vigil import report as rp
from boss_engine.vigil.render import confluence, html, markdown, sparkline

DAY = 86400


def _finding(fid, sev, region, start, dur, peak, line, service="checkout-api",
             signal="data-plane-p99-latency"):
    return {"id": fid, "kind": "threshold", "direction": "up", "sev": sev, "line": line,
            "duration_s": dur, "peak": peak, "start": start, "end": start + dur,
            "key": {"signal": signal, "region": region, "service": service},
            "severity": 90 if sev == 2 else 70, "detectors": {"threshold": 1.0}}


def _doc(findings, verdicts=None, regions=()):
    return rp.build(task={"id": "t", "name": "Weekly"}, period=(0, 7 * DAY), version=1,
                    generated_at=0, expires_at="2027-01-01T00:00:00Z",
                    scope={"regions": [{"key": r, "tier": t} for r, t in regions]},
                    coverage=[], health={"fleet": {"grade": "Watch", "score": 80}}, heatmap={},
                    availability_history={}, problems=[], resolved=[], findings=findings,
                    verdicts=verdicts or {}, sparklines={})


def test_breaches_list_sev2_first_with_service_region_start_duration_peak_and_line():
    found = [_finding("f3", 3, "eu-west-1", 3 * DAY, 1800, 0.9, 0.5),
             _finding("f2", 2, "ap-south-1", 5 * DAY, 5400, 2.4, 1.0),
             _finding("fx", 2, "na-east-1", DAY, 600, 3.0, 1.0),
             {"id": "other", "kind": "level", "direction": "up", "start": 0, "end": 300,
              "key": {"signal": "s", "region": "na-east-1"}}]
    doc = _doc(found, verdicts={"fx": {"verdict": "rejected"}},
               regions=(("eu-west-1", 0), ("ap-south-1", 1)))
    tb = doc["threshold_breaches"]
    assert [b["id"] for b in tb["breaches"]] == ["f2", "f3"]       # rejected and non-threshold out
    assert tb["counts"] == {"sev2": 1, "sev3": 1, "spikes": 0}
    b = tb["breaches"][0]
    assert (b["sev"], b["service"], b["region"], b["duration_s"], b["peak"], b["line"]) == \
        (2, "checkout-api", "ap-south-1", 5400, 2.4, 1.0)
    assert b["start"].startswith("1970-01-06")
    # Right after the KPI block in the document itself.
    keys = list(doc)
    assert keys.index("threshold_breaches") == keys.index("fleet") + 1
    assert rp.counts(doc)["threshold_breaches"] == 2


def test_every_renderer_shows_the_breaches_after_the_kpis():
    doc = _doc([_finding("f2", 2, "ap-south-1", 5 * DAY, 5400, 2.4, 1.0)])
    page = html.render(doc)
    assert page.index("Threshold breaches (Sev2 and Sev3)") < page.index("Region groups")
    assert page.index("Fleet health") < page.index("Threshold breaches")
    assert "1 h 30 min" in page and "above 1" in page and "Sev2" in page
    md = markdown.render(doc)
    assert md.index("## Threshold breaches") < md.index("## Region groups")
    assert "| Sev2 | checkout-api | ap-south-1 |" in md
    xml = confluence.render(doc)
    assert xml.index("Threshold breaches") < xml.index("Region groups")
    assert "<td>ap-south-1</td>" in xml and "<td>1 h 30 min</td>" in xml


def test_no_breach_is_said_not_left_blank():
    doc = _doc([])
    assert doc["threshold_breaches"] == {"breaches": [], "spikes": [],
                                         "counts": {"sev2": 0, "sev3": 0, "spikes": 0}}
    for out in (html.render(doc), markdown.render(doc), confluence.render(doc)):
        assert "No signal crossed a Sev2 or Sev3 threshold line in this period." in out


def test_every_renderer_also_annotates_the_metric_with_the_alert():
    """The enterprise addition: a per-metric "Alert annotations" line, beside the table."""
    doc = _doc([_finding("f2", 2, "ap-south-1", 5 * DAY, 5400, 2.4, 1.0)])
    for out in (html.render(doc), markdown.render(doc), confluence.render(doc)):
        assert "Alert annotations" in out
        assert "Sev2 in ap-south-1, above 1 for 1 h 30 min" in out


def test_no_empty_alert_annotation_section():
    doc = _doc([])
    for out in (html.render(doc), markdown.render(doc), confluence.render(doc)):
        assert "No metric findings" in out
        assert "Alert annotations" not in out


def test_spikes_and_ticket_spikes_are_listed_in_every_renderer():
    spike = {**_finding("sp", 2, "na-east-1", DAY, 300, 0.2, 0.05), "kind": "spike"}
    doc = _doc([spike])
    doc["customer_impact_spikes"] = [{"start": "2026-12-08T10:00:00Z", "count": 9,
                                      "usual_per_hour": 1.5, "common_words": ["login"]}]
    for out in (html.render(doc), markdown.render(doc), confluence.render(doc)):
        assert "One-bucket spikes (shown, never incidents)" in out and "na-east-1" in out
        assert "Ticket spikes no problem explains" in out and "9 tickets (usually 1.5/h)" in out


def test_sev2_and_sev3_lines_come_from_the_signals_thresholds():
    got = sparkline.threshold_lines([
        {"value": None, "color": "green"}, {"value": 0.5, "color": "orange"},
        {"value": 1.0, "color": "red"}, {"value": 0.8, "color": "blue", "sev": "Sev3"}])
    assert got == [{"sev": 2, "value": 1.0}, {"sev": 3, "value": 0.5}]
    assert sparkline.threshold_lines(None) == []


def test_a_sparkline_draws_the_lines_and_keeps_them_in_view():
    t = list(range(0, 3000, 300))
    v = [0.2, 0.3, 0.25, 0.4, 0.3, 0.2, 0.3, 0.35, 0.3, 0.2]
    svg = sparkline.svg(t, v, lines=[{"sev": 2, "value": 1.0}, {"sev": 3, "value": 0.5}])
    assert 'class="spark-sev2"' in svg and 'class="spark-sev3"' in svg
    # The Sev2 line (above every point) is inside the picture, not clipped off the top.
    y = float(svg.split('class="spark-sev2"')[1].split('y1="')[1].split('"')[0])
    assert 0 <= y <= sparkline.HEIGHT
    assert "spark-sev" not in sparkline.svg(t, v)


def test_the_watched_threshold_wins_and_a_conflicting_one_is_not_drawn():
    """S2 (#555): the signal's ``threshold`` (sev2, sev3) is what the detector watches."""
    sig = {"id": "s", "threshold": {"sev2": 500, "sev3": 300, "direction": "up"},
           "thresholds": [{"value": 1, "color": "red"}]}
    assert sparkline.signal_lines(sig) == [{"sev": 2, "value": 500.0}, {"sev": 3, "value": 300.0}]
    conflict = {**sig, "threshold": {**sig["threshold"], "conflict": True}}
    assert sparkline.signal_lines(conflict) == [{"sev": 2, "value": 1.0}]


def test_s2s_finding_shape_is_read_as_it_is_written():
    """#555's Finding: ``sev`` "sev2"/"sev3", ``line``, ``duration_s``; the peak is the observed
    value. A spike is never a breach."""
    f = {"id": "t1", "kind": "threshold", "direction": "up", "sev": "sev3", "line": 300.0,
         "duration_s": 1200, "observed": 420.0, "peak_ts": 3 * DAY + 600, "start": 3 * DAY,
         "end": 3 * DAY + 1200, "key": {"signal": "p99", "region": "eu-west-1",
                                       "service": "checkout-api"}, "severity": 70}
    spike = {**f, "id": "s1", "kind": "spike", "sev": "sev2"}
    b = _doc([f, spike])["threshold_breaches"]["breaches"]
    assert [(x["id"], x["sev"], x["peak"], x["line"], x["duration_s"]) for x in b] == \
        [("t1", 3, 420.0, 300.0, 1200)]


# --- P1 acceptance walk: units, spikes, percentages ---------------------------------------

def test_a_breach_takes_its_signals_unit_and_reads_as_a_percentage():
    """B1/minor: the engine's breach record has no unit of its own; the report takes the
    signal's (percentunit), so a 5xx ratio of 0.0821 over a 0.05 line reads 8.2% / 5%."""
    from boss_engine.vigil.render import breaches as br

    f = _finding("f2", 2, "eu-central-1", 5 * DAY, 2400, 0.0821, 0.05,
                 signal="data-plane-5xx-ratio")
    doc = rp.build(task={"id": "t", "name": "Weekly"}, period=(0, 7 * DAY), version=1,
                   generated_at=0, expires_at="2027-01-01T00:00:00Z",
                   scope={"regions": [{"key": "eu-central-1", "tier": 0}],
                          "signals": [{"id": "data-plane-5xx-ratio", "unit": "percentunit"}]},
                   coverage=[], health={"fleet": {"grade": "Watch", "score": 80}}, heatmap={},
                   availability_history={}, problems=[], resolved=[], findings=[f],
                   verdicts={}, sparklines={})
    b = doc["threshold_breaches"]["breaches"][0]
    assert b["unit"] == "percentunit"
    row = br.rows(doc)[0]
    assert row[6] == "8.2%" and row[7] == "above 5%"
    assert "8.2%" in markdown.render(doc)
    assert (br.value_text(0.99, "percentunit"), br.value_text(0.9995, "percentunit"),
            br.value_text(99.5, "percent"), br.value_text(0.0, "percentunit"),
            br.value_text(0.4, "s"), br.value_text(0.0125, "percentunit")) == \
        ("99%", "99.95%", "99.5%", "0%", "0.4 s", "1.3%")


def test_one_bucket_spikes_are_listed_apart_and_counted():
    spike = {**_finding("sp", 2, "na-east-1", DAY, 300, 0.2, 0.05), "kind": "spike"}
    doc = _doc([spike, _finding("f2", 2, "ap-south-1", 5 * DAY, 5400, 2.4, 1.0)])
    tb = doc["threshold_breaches"]
    assert [b["id"] for b in tb["breaches"]] == ["f2"]
    assert [b["id"] for b in tb["spikes"]] == ["sp"] and tb["spikes"][0]["spike"] is True
    assert tb["counts"] == {"sev2": 1, "sev3": 0, "spikes": 1}


def test_extreme_two_bucket_excursion_remains_visible_below_persistence():
    import numpy as np
    from boss_engine.vigil.detect.threshold import Lines, detect
    for direction, values, line in [("up", [0, 350, 800, 0], 200),
                                    ("down", [100, 19, 8, 100], 40)]:
        breaches, bursts = detect(np.array(values), Lines(line, None, direction), n=3, m=4, merge_gap=0)
        assert not breaches
        burst, = bursts
        assert (burst.s, burst.e, burst.peak) == (1, 2, 2)
