// Test support: a portal over a stub provider, the memory store, a controllable clock and a
// mailer that renders through the real G13 email set's render() (so every portal email is
// proven to be a valid G13 template) and keeps what it "sent".
import {
  render, validateTemplates,
} from "../../../../templates/apps/transactional-email/stacks/node/email/templates.mjs";
import { createPortal } from "../server/portal.mjs";
import { createMemoryStore } from "../server/store.mjs";
import { createDisputesStub } from "../server/providers/disputes-stub.mjs";

export const SECRET = "test-only-portal-secret-0123456789abcdef";
export { render, validateTemplates };

export function clock(start = "2026-12-10T10:00:00Z") {
  let t = new Date(start).getTime();
  const now = () => new Date(t);
  now.advance = (ms) => { t += ms; };
  return now;
}

export function g13Mailer(templates, theme = {}) {
  const outbox = [];
  return {
    outbox,
    async send(template, { to, vars, dedupeKey }) {
      const msg = render(templates, template, vars, theme);
      outbox.push({ template, to, dedupeKey, ...msg });
      return { status: "sent" };
    },
  };
}

export function makePortal({ provider = null, effectiveConfig = {}, now = clock(), mailer = null } = {}) {
  const p = provider || createDisputesStub({ now });
  const store = createMemoryStore();
  const holder = { mailer };
  const portal = createPortal({
    provider: p, store, secret: SECRET, baseUrl: "https://portal.example.test", effectiveConfig, now,
    mailer: { send: (...a) => holder.mailer.send(...a) }, logger: { warn() {}, error() {} },
  });
  if (!holder.mailer) holder.mailer = g13Mailer(portal.templates);
  return { portal, store, provider: p, now, mailer: holder.mailer };
}

/** The link token and the code out of the last sign-in email. */
export function lastSignIn(mailer) {
  const msg = [...mailer.outbox].reverse().find((m) => m.template === "portal_sign_in");
  if (!msg) return null;
  const token = decodeURIComponent(/token=([^\s&"]+)/.exec(msg.text)[1]);
  const code = /code on the sign-in page: (\d{6})/.exec(msg.text)[1];
  return { token, code, msg };
}
