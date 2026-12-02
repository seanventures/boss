"""A formatter's re-spelling is not a change of the file's data (video 2 chain, 2026-12-02): the
repository's own `gwlint --fix` re-wrote `path: /v1/payments` as `path: "/v1/payments"`, the
record called that hunk unexplained, and the corrected file's merge was blocked
("unexplained_hunk:h-01"). A hunk that only re-quotes or re-spaces values is `formatting`,
never unexplained; a real change of a value still is."""
from boss_engine.services import review_packet, validators as v

INPUT = 'tenant: lumen-pay\nroutes:\n  - path: /v1/payments\n    methods: ["GET"]\n'
QUOTED = 'tenant: lumen-pay\nroutes:\n  - path: "/v1/payments"\n    methods: ["GET"]\n'
MOVED = 'tenant: lumen-pay\nroutes:\n  - path: /v1/admin\n    methods: ["GET"]\n'


def test_same_data_is_value_equality_not_text_equality():
    assert v.same_data("  - path: /v1/payments", '  - path: "/v1/payments"')
    assert v.same_data("    rps: 10", "    rps:  10")
    assert not v.same_data("  - path: /v1/payments", "  - path: /v1/admin")
    assert not v.same_data("    rps: 10", '    rps: "10"')          # a number is not a string
    assert not v.same_data("  path: /x", "    path: /x")             # moved to another level
    assert not v.same_data(None, "a: 1") and not v.same_data("a: 1", None)


def _record(out_text):
    c = {"input": "config/tenants/lumen-pay.yaml", "output": "config/tenants/lumen-pay.yaml",
         "_input_text": INPUT}
    return v.record(c=c, validator={"name": "gwlint"}, version=None, before_raw=[],
                    after_raw=[], commands={"before": "x", "fix": None, "after": "x"},
                    exits={"before": 0, "after": 0}, out_text=out_text, auto_text=None)


def test_a_respelled_hunk_is_formatting_and_blocks_no_merge():
    rec = _record(QUOTED)
    assert rec["fixes"] and all(f.get("formatting") and not f.get("unexplained")
                                for f in rec["fixes"])
    assert all(h.get("formatting") for h in rec["hunks"])
    _f, _row, vs = review_packet.from_validation(rec)
    assert vs["unexplained_hunks"] == []


def test_a_changed_value_is_still_unexplained():
    rec = _record(MOVED)
    assert any(f.get("unexplained") for f in rec["fixes"])
    assert not any(h.get("formatting") for h in rec["hunks"])
    assert review_packet.from_validation(rec)[2]["unexplained_hunks"]
