// New test (G13 PR #635 fix-up, C5): EMAIL_PROFILE=mailpit resolves SMTP defaults for the local
// Mailpit dev/CI/e2e catcher (EMAIL_PROVIDER=smtp, SMTP_HOST=mailpit, SMTP_PORT=1025,
// SMTP_TLS=none), an explicit environment variable still wins over the profile default, the
// profile is refused outright in production, and an unknown profile name is refused too. No test
// reaches the network or uses a real credential.
import { test } from "node:test";
import assert from "node:assert/strict";

import { loadEmailConfig, EmailConfigError } from "../../email/config.mjs";

const BASE_URL = "http://localhost:3000";

test("EMAIL_PROFILE=mailpit resolves the documented SMTP defaults", () => {
  const config = loadEmailConfig({ EMAIL_PROFILE: "mailpit", APP_BASE_URL: BASE_URL });
  assert.equal(config.provider, "smtp");
  assert.equal(config.smtp.host, "mailpit");
  assert.equal(config.smtp.port, 1025);
  assert.equal(config.smtp.tls, "none");
});

test("an explicit SMTP_HOST (or other env var) overrides the mailpit profile default", () => {
  const config = loadEmailConfig({
    EMAIL_PROFILE: "mailpit", APP_BASE_URL: BASE_URL,
    SMTP_HOST: "custom-host", SMTP_PORT: "2525", SMTP_TLS: "starttls",
  });
  assert.equal(config.smtp.host, "custom-host");
  assert.equal(config.smtp.port, 2525);
  assert.equal(config.smtp.tls, "starttls");
});

test("EMAIL_PROFILE=mailpit is refused in production (NODE_ENV)", () => {
  assert.throws(
    () => loadEmailConfig({
      EMAIL_PROFILE: "mailpit", APP_BASE_URL: "https://shop.example.test",
      NODE_ENV: "production", EMAIL_UNSUBSCRIBE_SECRET: "test-unsubscribe-secret-for-production-boot",
    }),
    EmailConfigError,
  );
});

test("EMAIL_PROFILE=mailpit is refused in production (APP_ENV)", () => {
  assert.throws(
    () => loadEmailConfig({
      EMAIL_PROFILE: "mailpit", APP_BASE_URL: "https://shop.example.test",
      APP_ENV: "production", EMAIL_UNSUBSCRIBE_SECRET: "test-unsubscribe-secret-for-production-boot",
    }),
    EmailConfigError,
  );
});

test("an unknown EMAIL_PROFILE value is refused", () => {
  assert.throws(
    () => loadEmailConfig({ EMAIL_PROFILE: "bogus", APP_BASE_URL: BASE_URL }),
    EmailConfigError,
  );
});

test("EMAIL_PROFILE unset keeps prior defaults (no behaviour change for existing callers)", () => {
  const config = loadEmailConfig({ APP_BASE_URL: BASE_URL });
  assert.equal(config.provider, "catcher");
});
