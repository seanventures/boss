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
    assert tb["counts"] == {"sev2": 1, "sev3": 1}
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
    assert doc["threshold_breaches"] == {"breaches": [], "counts": {"sev2": 0, "sev3": 0}}
    for out in (html.render(doc), markdown.render(doc), confluence.render(doc)):
        assert "No signal crossed a Sev2 or Sev3 threshold line in this period." in out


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
