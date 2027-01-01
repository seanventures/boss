"""The sample Case Management pack app's request handlers (a fixture: synthetic data only).

`read_case` serves one case with its notes; `ingest` takes one alert file. This is the
KNOWN-GOOD release: notes load in one batched query, and ingest dedupes against every alert
already stored (upstream files overlap, so the same alert arrives in several files)."""


def read_case(db, case_id):
    case = db.query("case", case_id)
    notes = db.query("notes_for_case", case_id)          # one batched query
    return {**case, "notes": notes}


def ingest(rows, store):
    fresh = [r for r in rows if r["alert_id"] not in store.seen]
    store.seen.update(r["alert_id"] for r in fresh)
    store.alerts.extend(fresh)
    return fresh
