-- Regulatory change pack, attestation state (stream feat/p3-attest).
-- The pack API is stateless: every worker reads and writes this, nothing is kept in process.
-- Applied to the pack's own Postgres (app runtime contract), not the BOSS control-plane schema.
-- Idempotent: safe to apply on every start.

-- Who owns each control (assigned by the compliance admin or lead).
CREATE TABLE IF NOT EXISTS reg_attest_owners (
  control_id   TEXT PRIMARY KEY,
  owner_id     TEXT NOT NULL,
  assigned_by  TEXT NOT NULL,
  assigned_at  TIMESTAMPTZ NOT NULL
);

-- Each control's schedule as last applied: its cadence and the latest period opened.
CREATE TABLE IF NOT EXISTS reg_attest_schedules (
  control_id   TEXT PRIMARY KEY,
  cadence      TEXT NOT NULL,
  last_period  TEXT NOT NULL,
  last_due     DATE NOT NULL,
  updated_at   TIMESTAMPTZ NOT NULL
);

-- One attestation per control and period. `record` is the whole record (reg_attest.attestation
-- .Attestation.as_dict); the columns beside it are what workers query and lock on.
CREATE TABLE IF NOT EXISTS reg_attest_attestations (
  id                TEXT PRIMARY KEY,
  control_id        TEXT NOT NULL,
  period            TEXT NOT NULL,
  due               DATE NOT NULL,
  owner_id          TEXT NOT NULL,
  status            TEXT NOT NULL,
  escalation_level  INTEGER NOT NULL DEFAULT 0,
  record            JSONB NOT NULL,
  updated_at        TIMESTAMPTZ NOT NULL,
  UNIQUE (control_id, period)
);
CREATE INDEX IF NOT EXISTS reg_attest_attestations_open ON reg_attest_attestations (status, due);

-- Escalation steps taken. The primary key is what makes a step fire exactly once, whichever
-- worker runs the sweep and however many restarts happen between "due" and "escalate".
CREATE TABLE IF NOT EXISTS reg_attest_escalations (
  attestation_id  TEXT NOT NULL REFERENCES reg_attest_attestations (id),
  level           INTEGER NOT NULL,
  escalated_at    TIMESTAMPTZ NOT NULL,
  recipients      JSONB NOT NULL,
  audit_seq       BIGINT,
  PRIMARY KEY (attestation_id, level)
);

-- The notification outbox, written in the same transaction as the step that caused it.
CREATE TABLE IF NOT EXISTS reg_attest_notifications (
  id              BIGSERIAL PRIMARY KEY,
  attestation_id  TEXT NOT NULL,
  level           INTEGER NOT NULL,
  recipient_id    TEXT NOT NULL,
  subject         TEXT NOT NULL,
  body            TEXT NOT NULL,
  created_at      TIMESTAMPTZ NOT NULL,
  delivered_at    TIMESTAMPTZ
);

-- The hash-chained audit trail (reg_attest.audit). `ts` is kept as the exact ISO text that was
-- hashed; `object_id` links each event to its attestation, control or report.
CREATE TABLE IF NOT EXISTS reg_attest_audit (
  seq          BIGINT PRIMARY KEY,
  ts           TEXT NOT NULL,
  action       TEXT NOT NULL,
  actor_id     TEXT NOT NULL,
  object_type  TEXT NOT NULL,
  object_id    TEXT NOT NULL,
  details      JSONB NOT NULL,
  prev_hash    TEXT NOT NULL,
  hash         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reg_attest_audit_object ON reg_attest_audit (object_id, seq);
