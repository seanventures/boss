"""The sample app's own checks: what the governed build's test gate runs on a candidate
release. They check behaviour on small inputs, as a real unit suite would."""


def check_read_case_returns_the_notes(h, db):
    got = h.read_case(db, 1)
    assert got["id"] == 1 and len(got["notes"]) == len(db.note_ids[1])


def check_read_case_is_not_n_plus_one_on_a_normal_case(h, db):
    db.queries = 0
    h.read_case(db, 1)
    assert db.queries <= 3, f"{db.queries} queries for one case"


def check_ingest_dedupes_across_files(h, store):
    h.ingest([{"alert_id": 1}, {"alert_id": 2}], store)
    again = h.ingest([{"alert_id": 2}, {"alert_id": 3}], store)
    assert [r["alert_id"] for r in again] == [3]
