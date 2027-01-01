-- The shared customer portal's tables, in the pack app's own Postgres (never BOSS's database).
-- A pack that embeds the portal applies this file with its own migrations. Idempotent.
-- Secrets are never stored: link tokens and session ids as SHA-256, codes as an HMAC.

CREATE TABLE IF NOT EXISTS portal_rate_counters (
  bucket        text        NOT NULL,
  window_start  bigint      NOT NULL,
  count         integer     NOT NULL DEFAULT 0,
  expires_at    timestamptz NOT NULL,
  PRIMARY KEY (bucket, window_start)
);
CREATE INDEX IF NOT EXISTS portal_rate_counters_expires ON portal_rate_counters (expires_at);

CREATE TABLE IF NOT EXISTS portal_sign_in_challenges (
  id            text        PRIMARY KEY,
  customer_id   text        NOT NULL,
  contact_hash  text        NOT NULL,
  link_hash     text        NOT NULL UNIQUE,
  code_mac      text        NOT NULL,
  attempts      integer     NOT NULL DEFAULT 0,
  created_at    timestamptz NOT NULL,
  expires_at    timestamptz NOT NULL,
  consumed_at   timestamptz
);
CREATE INDEX IF NOT EXISTS portal_challenges_contact ON portal_sign_in_challenges (contact_hash, created_at DESC);

CREATE TABLE IF NOT EXISTS portal_sessions (
  id_hash              text        PRIMARY KEY,
  customer_id          text        NOT NULL,
  created_at           timestamptz NOT NULL,
  idle_expires_at      timestamptz NOT NULL,
  absolute_expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS portal_sessions_customer ON portal_sessions (customer_id);

CREATE TABLE IF NOT EXISTS portal_notifications (
  id            text        PRIMARY KEY,
  customer_id   text        NOT NULL,
  item_ref      text        NOT NULL,
  event         text        NOT NULL,
  title         text        NOT NULL,
  body          text        NOT NULL,
  created_at    timestamptz NOT NULL,
  read_at       timestamptz,
  email_status  text
);
CREATE INDEX IF NOT EXISTS portal_notifications_customer ON portal_notifications (customer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS portal_email_log (
  dedupe_key    text        PRIMARY KEY,
  customer_id   text        NOT NULL,
  item_ref      text        NOT NULL,
  template      text        NOT NULL,
  sent_at       timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS portal_email_log_item ON portal_email_log (customer_id, item_ref, sent_at);

CREATE TABLE IF NOT EXISTS portal_audit_events (
  id            bigserial   PRIMARY KEY,
  at            timestamptz NOT NULL,
  event         text        NOT NULL,
  customer_id   text,
  item_ref      text,
  payload       jsonb       NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS portal_audit_customer ON portal_audit_events (customer_id, at);
