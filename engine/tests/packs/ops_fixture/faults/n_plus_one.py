"""A bad release (a fixture fault): case notes load one query per note."""


def read_case(db, case_id):
    case = db.query("case", case_id)
    notes = [db.query("note", n) for n in db.query("note_ids", case_id)]
    return {**case, "notes": notes}


def ingest(rows, store):
    fresh = [r for r in rows if r["alert_id"] not in store.seen]
    store.seen.update(r["alert_id"] for r in fresh)
    store.alerts.extend(fresh)
    return fresh
