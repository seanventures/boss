-- customer-ops-disputes: the pack app's own tables (its Postgres, not BOSS's).
-- Documents are JSONB with a version for optimistic concurrency; the audit trail is
-- append-only and hash-chained (disputes_app/audit.py).

CREATE TABLE IF NOT EXISTS disputes_docs (
    kind        text        NOT NULL,
    id          text        NOT NULL,
    version     integer     NOT NULL,
    doc         jsonb       NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, id)
);
CREATE INDEX IF NOT EXISTS disputes_docs_state ON disputes_docs (kind, (doc->>'state'));

CREATE TABLE IF NOT EXISTS disputes_counters (
    name   text   PRIMARY KEY,
    value  bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS disputes_audit (
    seq         bigint PRIMARY KEY,
    dispute_id  text,
    event       jsonb  NOT NULL
);
CREATE INDEX IF NOT EXISTS disputes_audit_dispute ON disputes_audit (dispute_id, seq);

-- The audit trail only grows: no UPDATE or DELETE reaches it.
CREATE OR REPLACE FUNCTION disputes_audit_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'the disputes audit trail is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS disputes_audit_no_change ON disputes_audit;
CREATE TRIGGER disputes_audit_no_change BEFORE UPDATE OR DELETE ON disputes_audit
    FOR EACH ROW EXECUTE FUNCTION disputes_audit_append_only();

CREATE TABLE IF NOT EXISTS disputes_blobs (
    id          text  PRIMARY KEY,
    dispute_id  text  NOT NULL,
    sha256      text  NOT NULL,
    content     bytea NOT NULL
);
