"""Alert ingest (SPEC §2 J1.1, §3.3, §10; controls CM-01/CM-02; AT-01–AT-03).

Sources (`integrations.ingest_sources[]`):

  * `sftp` / `folder` — a drop directory. Discovery goes through the Phase 1 pack connector
    `mock_file_drop` (or a real drop connector with the same operations): `poll_drops` names
    what appeared. CSV and JSON Lines are parsed here (and the connector's own JSON alert files
    through `read_drop`). A file is idempotent on its SHA-256; it moves to `processed/` (with a
    `<name>.errors.csv` listing rejected rows, if any) or, when nothing in it is usable, to
    `rejected/`.
  * `rest` — batches posted to `POST /v1/packs/case-mgmt/alerts` (at most 1,000, idempotent on
    the Idempotency-Key), or pulled from a REST system through the `mock_rest` connector.

Every row is validated against the alert schema (plus the overlay's custom alert fields), then
deduped (`sha256(source_system|type|subject|sorted(flagged txns))`: an open match within the
window is merged; a closed match makes a new alert with `related_alert_id`), scored, created in
`new` and routed by the system to a queue (`queued`). Counts reconcile: received = created +
duplicate + rejected, on `ingest.file_processed`.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from . import pii
from .model import Account, Alert, Customer, IngestFile
from .queues import route, sla_due
from .scoring import score
from .service import CaseCore
from .statemachine import SYSTEM, Actor, TransitionRefused

MAX_REST_BATCH = 1000
#: The pack's alert schema (alert-csv/v1). List fields are ';'-separated in CSV.
COLUMNS = ("source_system", "source_ref", "type", "typology_ids", "subject_customer_id",
           "flagged_txn_ids", "amount_total", "raw_score", "segment")
REQUIRED = ("source_ref", "type", "subject_customer_id", "amount_total")
OPEN = ("new", "queued", "in_triage", "pending_fp_approval")


@dataclass
class IngestReport:
    source_id: str
    name: str = ""
    received: int = 0
    created: int = 0
    duplicate: int = 0
    rejected: int = 0
    alert_ids: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    replayed: bool = False
    disposition: str = "processed"

    def to_dict(self) -> dict[str, Any]:
        return {"source_id": self.source_id, "name": self.name, "received": self.received,
                "created": self.created, "duplicate": self.duplicate,
                "rejected": self.rejected, "alert_ids": list(self.alert_ids),
                "errors": list(self.errors), "replayed": self.replayed,
                "disposition": self.disposition}


def dedupe_hash(source_system: str, type_: str, subject: str, txns: Iterable[str]) -> str:
    key = "|".join([source_system, type_, subject, ",".join(sorted(txns))])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _split(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value).replace(",", ";").split(";") if p.strip()]


class Ingester:
    def __init__(self, core: CaseCore, *, core_banking: Any = None):
        self.core = core
        #: an optional pack connector (mock_core_banking or a real one) for subject lookup
        self.core_banking = core_banking

    # ---- sources -----------------------------------------------------------------------------

    def source(self, source_id: str) -> dict[str, Any]:
        for s in self.core.config.get("integrations", "ingest_sources"):
            if s.get("id") == source_id:
                return s
        if source_id == "rest":
            return {"id": "rest", "kind": "rest", "schema": "alert-json/v1", "mapping": {}}
        raise TransitionRefused(f"no ingest source {source_id}", status=404, code="not_found")

    def _map(self, source: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any]:
        mapping = source.get("mapping") or {}
        out = dict(row)
        for pack_field, source_field in mapping.items():
            if source_field in row:
                out[pack_field] = row[source_field]
        return out

    # ---- validation --------------------------------------------------------------------------

    def _resolve_subject(self, row: dict[str, Any]) -> Optional[str]:
        if row.get("subject_customer_id"):
            return str(row["subject_customer_id"]).strip()
        account_id = row.get("account_id")
        if not account_id:
            return None
        acc = self.core.store.get(Account, str(account_id), self.core.tenant)
        if acc is not None:
            return acc.customer_id
        if self.core_banking is not None:
            try:
                return self.core_banking.call("get_account", account_id=str(account_id)
                                              )["customer_id"]
            except Exception:   # a lookup failure is a row rejection, never a crash
                return None
        return None

    def validate(self, source: Mapping[str, Any], raw: Mapping[str, Any]
                 ) -> tuple[Optional[dict[str, Any]], Optional[str]]:
        row = self._map(source, raw)
        row["subject_customer_id"] = self._resolve_subject(row)
        missing = [k for k in REQUIRED if row.get(k) in (None, "")]
        if missing:
            return None, f"missing {', '.join(missing)}"
        types = self.core.config.get("fields", "alert_types")
        if row["type"] not in types:
            return None, f"type {row['type']!r} is not a configured alert type"
        try:
            amount = Decimal(str(row["amount_total"]))
            if amount < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return None, "amount_total is not a non-negative number"
        raw_score = row.get("raw_score")
        try:
            raw_score = float(raw_score) if raw_score not in (None, "") else None
        except ValueError:
            return None, "raw_score is not a number"
        custom_keys = {f["key"] for f in self.core.config.values["fields"]["alert_fields"]}
        custom_in = {k: row[k] for k in custom_keys if k in row}
        custom_in.update(row.get("custom_fields") or {})
        try:
            custom = pii.validate_custom(self.core.config, "alert", custom_in, row["type"])
        except ValueError as err:
            return None, str(err)
        return {
            "source_system": str(row.get("source_system") or source.get("id") or "unknown"),
            "source_ref": str(row["source_ref"]),
            "type": row["type"],
            "typology_ids": _split(row.get("typology_ids")),
            "subject_customer_id": row["subject_customer_id"],
            "flagged_txn_ids": _split(row.get("flagged_txn_ids")),
            "amount_total": amount,
            "raw_score": raw_score,
            "segment": row.get("segment") or None,
            "custom_fields": custom,
        }, None

    # ---- rows --------------------------------------------------------------------------------

    def ingest_rows(self, source_id: str, rows: Iterable[Mapping[str, Any]], *,
                    name: str = "", actor: Actor = SYSTEM,
                    received_at: Optional[datetime] = None) -> IngestReport:
        source = self.source(source_id)
        report = IngestReport(source_id=source_id, name=name)
        for i, raw in enumerate(rows, start=1):
            report.received += 1
            clean, reason = self.validate(source, raw)
            if clean is None:
                report.rejected += 1
                report.errors.append({"row": i, "reason": reason,
                                      "source_ref": str(raw.get("source_ref", ""))})
                self.core.record("ingest.row_rejected", actor=actor, object_type="ingest",
                                 object_id=name or source_id,
                                 after={"row": i, "reason": reason})
                continue
            merged = self._merge_duplicate(clean, actor)
            if merged is not None:
                report.duplicate += 1
                report.alert_ids.append(merged)
                continue
            alert = self._create(clean, actor, received_at or self.core.now())
            report.created += 1
            report.alert_ids.append(alert.alert_id)
        return report

    def _merge_duplicate(self, clean: dict[str, Any], actor: Actor) -> Optional[str]:
        h = dedupe_hash(clean["source_system"], clean["type"], clean["subject_customer_id"],
                        clean["flagged_txn_ids"])
        window = timedelta(days=int(self.core.config.get("rules", "ingest_dedupe_window_days")))
        since = self.core.now() - window
        for a in self.core.store.list(Alert, self.core.tenant, dedupe_hash=h, state=list(OPEN)):
            if a.ingested_at is None or a.ingested_at >= since:
                with self.core.store.transaction():
                    fresh = self.core.alert(a.alert_id)
                    if clean["source_ref"] not in fresh.source_refs:
                        fresh.source_refs = [*fresh.source_refs, clean["source_ref"]]
                    self.core._save(fresh, actor)
                    self.core.record("alert.deduplicated", actor=actor, object_type="alert",
                                     object_id=fresh.alert_id,
                                     after={"source_ref": clean["source_ref"],
                                            "source_refs": fresh.source_refs})
                return a.alert_id
        return None

    def _create(self, clean: dict[str, Any], actor: Actor, received_at: datetime) -> Alert:
        core = self.core
        h = dedupe_hash(clean["source_system"], clean["type"], clean["subject_customer_id"],
                        clean["flagged_txn_ids"])
        with core.store.transaction():
            prior = core.store.list(Alert, core.tenant,
                                    subject_customer_id=clean["subject_customer_id"])
            related = next((a.alert_id for a in sorted(prior, key=lambda a: a.alert_id,
                                                       reverse=True)
                            if a.dedupe_hash == h and a.state not in OPEN), None)
            cust = core.store.get(Customer, clean["subject_customer_id"], core.tenant)
            result = score(core.config, raw_score=clean["raw_score"],
                           typology_ids=clean["typology_ids"],
                           kyc_rating=cust.kyc_risk_rating if cust else None,
                           amount=clean["amount_total"], prior_alerts=len(prior),
                           pep_status=cust.pep_status if cust else None)
            n = core.store.next_seq("alert", core.tenant)
            alert = Alert(alert_id=f"ALR-{n:06d}", source_system=clean["source_system"],
                          source_refs=[clean["source_ref"]], type=clean["type"],
                          typology_ids=clean["typology_ids"],
                          subject_customer_id=clean["subject_customer_id"],
                          flagged_txn_ids=clean["flagged_txn_ids"],
                          amount_total=clean["amount_total"], raw_score=clean["raw_score"],
                          risk_score=result["risk_score"], risk_band=result["risk_band"],
                          score_breakdown=result["breakdown"], state="new",
                          ingested_at=received_at, dedupe_hash=h, related_alert_id=related,
                          custom_fields=clean["custom_fields"])
            core._save(alert, actor)
            core.record("alert.ingested", actor=actor, object_type="alert",
                        object_id=alert.alert_id,
                        after={"source_system": alert.source_system,
                               "source_ref": clean["source_ref"], "type": alert.type,
                               "related_alert_id": related})
            core.record("alert.scored", actor=SYSTEM, object_type="alert",
                        object_id=alert.alert_id,
                        after={"risk_score": alert.risk_score, "risk_band": alert.risk_band,
                               "breakdown": result["breakdown"]})
            segment = clean.get("segment") or (cust.segment if cust else None)
            queue = route(core.config, alert, segment)
            alert.queue_id = queue["id"]
            alert.sla_due_at = sla_due(queue, alert.risk_band, received_at)
            before = alert.state
            core.alert_machine.fire(alert, "route", core._ctx(SYSTEM, {}, queue))
            core._save(alert, SYSTEM)
            core.record("alert.routed", actor=SYSTEM, object_type="alert",
                        object_id=alert.alert_id,
                        after={"queue_id": alert.queue_id, "from": before, "to": alert.state,
                               "sla_due_at": alert.sla_due_at})
            return alert

    # ---- files -------------------------------------------------------------------------------

    def parse(self, name: str, data: bytes) -> list[dict[str, Any]]:
        text = data.decode("utf-8-sig")
        if name.endswith(".csv"):
            return [dict(r) for r in csv.DictReader(io.StringIO(text))]
        if name.endswith((".jsonl", ".ndjson")):
            return [json.loads(line) for line in text.splitlines() if line.strip()]
        if name.endswith(".json"):
            doc = json.loads(text)
            return doc if isinstance(doc, list) else [doc]
        raise ValueError(f"{name}: unsupported format (CSV, JSON Lines or JSON)")

    def ingest_file(self, source_id: str, path: Path, *, actor: Actor = SYSTEM,
                    move: bool = True) -> IngestReport:
        path = Path(path)
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        core = self.core
        done = core.store.get(IngestFile, digest, core.tenant)
        if done is not None:                                   # idempotent on the file hash
            rep = IngestReport(source_id=source_id, name=done.name, received=done.received,
                               created=done.created, duplicate=done.duplicate,
                               rejected=done.rejected, alert_ids=list(done.alert_ids),
                               replayed=True, disposition=done.disposition)
            if move:
                self._move(path, rep.disposition, [])
            return rep
        core.record("ingest.file_received", actor=actor, object_type="ingest",
                    object_id=path.name, after={"sha256": digest, "size": len(data),
                                                "source_id": source_id})
        try:
            rows = self.parse(path.name, data)
            report = self.ingest_rows(source_id, rows, name=path.name, actor=actor)
        except (json.JSONDecodeError, UnicodeDecodeError):
            report = IngestReport(source_id=source_id, name=path.name,
                                  errors=[{"row": 0, "reason": "the file is not valid JSON or UTF-8 text"}])
        except ValueError:
            report = IngestReport(source_id=source_id, name=path.name,
                                  errors=[{"row": 0, "reason": "unsupported or unreadable format (CSV, JSON Lines or JSON)"}])
        if report.created == 0 and report.duplicate == 0:
            report.disposition = "rejected"
        self._finish(path, digest, report, actor, move=move)
        return report

    def _finish(self, path: Path, digest: str, report: IngestReport, actor: Actor, *,
                move: bool) -> None:
        core = self.core
        core._save(IngestFile(file_id=digest, source_id=report.source_id, name=report.name,
                              received=report.received, created=report.created,
                              duplicate=report.duplicate, rejected=report.rejected,
                              disposition=report.disposition, alert_ids=report.alert_ids),
                   actor)
        core.record("ingest.file_processed", actor=actor, object_type="ingest",
                    object_id=report.name,
                    after={"sha256": digest, "received": report.received,
                           "created": report.created, "duplicate": report.duplicate,
                           "rejected": report.rejected, "disposition": report.disposition})
        if move:
            self._move(path, report.disposition, report.errors)

    def _move(self, path: Path, disposition: str, errors: list[dict[str, Any]]) -> None:
        if not path.exists():
            return
        target = path.parent / disposition
        target.mkdir(exist_ok=True)
        dest = target / path.name
        shutil.move(str(path), str(dest))
        if errors:
            with open(target / f"{path.name}.errors.csv", "w", newline="",
                      encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=["row", "source_ref", "reason"])
                w.writeheader()
                for e in errors:
                    w.writerow({"row": e.get("row"), "source_ref": e.get("source_ref", ""),
                                "reason": e.get("reason")})

    def poll_drop(self, source_id: str, connector: Any, *, actor: Actor = SYSTEM
                  ) -> list[IngestReport]:
        """One pass over a drop through its pack connector: `poll_drops(cursor)` names the new
        files; each is ingested and moved. The cursor is stored, so any worker can poll."""
        core = self.core
        memo = core.store.recall("ingest_cursor", source_id, core.tenant) or {}
        polled = connector.call("poll_drops", cursor=memo.get("cursor", ""))
        drop_dir = Path(connector.config["drop_dir"])
        reports = []
        for name in polled["files"]:
            path = drop_dir / name
            if path.is_file():
                reports.append(self.ingest_file(source_id, path, actor=actor))
        if polled["files"]:
            core.store.remember("ingest_cursor", source_id, {"cursor": polled["cursor"]},
                                core.tenant)
        return reports

    # ---- REST --------------------------------------------------------------------------------

    def ingest_batch(self, alerts: list[Mapping[str, Any]], *, idempotency_key: str,
                     source_id: str = "rest", actor: Actor = SYSTEM) -> IngestReport:
        if not idempotency_key or not str(idempotency_key).strip():
            raise TransitionRefused("an Idempotency-Key is required", status=400,
                                    code="bad_request")
        if len(alerts) > MAX_REST_BATCH:
            raise TransitionRefused(f"a batch holds at most {MAX_REST_BATCH} alerts",
                                    status=413, code="batch_too_large")
        core = self.core
        seen = core.store.recall("rest_batch", idempotency_key, core.tenant)
        if seen is not None:
            rep = IngestReport(**{k: v for k, v in seen.items() if k != "replayed"})
            rep.replayed = True
            return rep
        with core.store.transaction():
            report = self.ingest_rows(source_id, alerts, name=f"rest:{idempotency_key}",
                                      actor=actor)
            core.record("ingest.file_processed", actor=actor, object_type="ingest",
                        object_id=report.name,
                        after={"received": report.received, "created": report.created,
                               "duplicate": report.duplicate, "rejected": report.rejected})
            core.store.remember("rest_batch", idempotency_key, report.to_dict(), core.tenant)
        return report

    def pull_rest(self, source_id: str, connector: Any, *, actor: Actor = SYSTEM
                  ) -> IngestReport:
        """Pull a batch from a REST system through its pack connector (`mock_rest`): GET the
        source's endpoint; the body's hash is the idempotency key."""
        source = self.source(source_id)
        answer = connector.call("request", method="GET", path=source.get("endpoint", "/alerts"))
        if answer.get("status") != 200:
            raise TransitionRefused(f"source {source_id} answered {answer.get('status')}",
                                    status=502, code="source_unavailable")
        body = answer.get("body") or []
        key = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        return self.ingest_batch(list(body), idempotency_key=f"{source_id}:{key}",
                                 source_id=source_id, actor=actor)


__all__ = ["COLUMNS", "IngestReport", "Ingester", "MAX_REST_BATCH", "dedupe_hash"]
