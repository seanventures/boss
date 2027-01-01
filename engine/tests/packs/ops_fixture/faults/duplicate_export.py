"""A bad release (a fixture fault): ingest dedupes only within one file, so the alerts every
overlapping upstream file repeats are ingested again."""


def read_case(db, case_id):
    case = db.query("case", case_id)
    notes = db.query("notes_for_case", case_id)
    return {**case, "notes": notes}


def ingest(rows, store):
    seen = set()
    fresh = []
    for r in rows:
        if r["alert_id"] not in seen:
            seen.add(r["alert_id"])
            fresh.append(r)
    store.alerts.extend(fresh)
    return fresh
