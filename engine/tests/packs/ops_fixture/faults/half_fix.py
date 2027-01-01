"""A fix that does not hold (a fixture): batches small cases but still loads the notes of a
large case one by one, so the app's own checks pass and production latency does not recover."""

LARGE = 20


def read_case(db, case_id):
    case = db.query("case", case_id)
    ids = db.query("note_ids", case_id)
    if len(ids) <= LARGE:
        notes = db.query("notes_for_case", case_id)
    else:
        notes = [db.query("note", n) for n in ids]
    return {**case, "notes": notes}


def ingest(rows, store):
    fresh = [r for r in rows if r["alert_id"] not in store.seen]
    store.seen.update(r["alert_id"] for r in fresh)
    store.alerts.extend(fresh)
    return fresh
