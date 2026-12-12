"""Every grade in the report says why (#541 review), and S2's region notices travel as fields."""
from __future__ import annotations

from boss_engine.vigil import report


def test_a_region_at_99_7_against_99_9_says_why_it_scores_about_30():
    """99.7% against a 99.9% objective uses three times the error budget: the availability
    component scores 0 (0 at twice the budget), and the missed objective caps the score at 69.
    The cap is a ceiling, so the score is the weighted components, about 30: the why says so."""
    unit = {"region": "eu-west-1", "service": "api", "score": 30.0, "grade": "Unhealthy",
            "availability": 0.997, "availability_missed": True,
            "components": {"availability": 0.0, "errors": 0.0, "latency": 100.0,
                           "saturation": None, "anomaly": 100.0}, "why": []}
    row = {"name": "eu-west-1", "grade": "Unhealthy", "score": 30.0,
           "why": ["availability 99.700% below the 99.90% objective (capped)"]}
    why = report.grade_why(row, [unit])
    assert why[0].startswith("availability 99.700% below")
    assert any("api: score 30" in w and "availability 0/100" in w and "errors 0/100" in w
               and "missed its objective" in w for w in why), why


def test_a_healthy_region_and_a_roll_up_still_say_why():
    unit = {"region": "r", "service": "api", "score": 97.0, "grade": "Healthy",
            "availability": 0.9999, "availability_missed": False,
            "components": {"availability": 99.0}, "why": []}
    assert report.grade_why({"name": "r", "grade": "Healthy", "score": 97.0, "why": []},
                            [unit])
    assert report.rollup_why({"grade": "Watch", "score": 80.0, "worst": "r", "why": []}) == \
        ["score 80: traffic-weighted over its members; worst member r"]
    assert report.rollup_why({"grade": "Unknown", "score": None, "why": []}) == \
        ["not enough data to grade"]
