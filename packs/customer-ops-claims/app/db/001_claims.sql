-- The claims pack's own database (app runtime contract: DATABASE_URL). Idempotent: the preview
-- seed and every start apply it. One table per record kind, each (id, claim_id, JSON body);
-- the columns a queue or a lookup filters on are generated from the body so the code has one
-- source of truth. The audit trail is append-only and hash-chained.

CREATE TABLE IF NOT EXISTS claims_claim (
  id          text PRIMARY KEY,
  claim_id    text,
  data        jsonb NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  number      text GENERATED ALWAYS AS (data->>'number') STORED,
  state       text GENERATED ALWAYS AS (data->>'state') STORED,
  queue       text GENERATED ALWAYS AS (data->>'queue') STORED,
  policy_id   text GENERATED ALWAYS AS (data->>'policy_id') STORED
);
CREATE UNIQUE INDEX IF NOT EXISTS claims_claim_number ON claims_claim (number);
CREATE INDEX IF NOT EXISTS claims_claim_queue ON claims_claim (queue, state);
CREATE INDEX IF NOT EXISTS claims_claim_policy ON claims_claim (policy_id);

DO $$
DECLARE kind text;
BEGIN
  FOREACH kind IN ARRAY ARRAY['document','reserve','payout','approval','note','staff','outbox',
                         'setting']
  LOOP
    EXECUTE format('CREATE TABLE IF NOT EXISTS claims_%s (
        id text PRIMARY KEY, claim_id text, data jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now())', kind);
    EXECUTE format('CREATE INDEX IF NOT EXISTS claims_%s_claim ON claims_%s (claim_id)',
                   kind, kind);
  END LOOP;
END $$;

CREATE TABLE IF NOT EXISTS claims_blob (
  id       text PRIMARY KEY,
  content  bytea NOT NULL
);

CREATE TABLE IF NOT EXISTS claims_sequence (
  name   text PRIMARY KEY,
  value  bigint NOT NULL
);

CREATE TABLE IF NOT EXISTS claims_audit (
  seq        bigserial PRIMARY KEY,
  claim_id   text,
  body       jsonb NOT NULL,
  prev_hash  text NOT NULL,
  hash       text NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS claims_audit_claim ON claims_audit (claim_id, seq);

-- Append-only: the app's role may insert, never update or delete, an audit row.
CREATE OR REPLACE FUNCTION claims_audit_is_append_only() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'claims_audit is append-only';
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS claims_audit_no_change ON claims_audit;
CREATE TRIGGER claims_audit_no_change BEFORE UPDATE OR DELETE ON claims_audit
  FOR EACH ROW EXECUTE FUNCTION claims_audit_is_append_only();
