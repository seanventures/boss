# The shared customer status portal

A customer-facing, mobile-first status page plus notifications. Both customer-operations packs
embed it: disputes and chargebacks (banking) and claims (insurance). The pack owns its items
and their lifecycle. The portal owns everything the customer touches:

- **Sign-in** with a magic link or a one-time code. One email carries both, and there are no
  passwords at all.
- **Sessions**, and **access control**, so a customer sees only their own items.
- **The status page:** a status timeline, the documents the team asked for (with upload), and
  messages.
- **Notifications:** an in-app notification for every change, and an email through the G13 email
  set. There's one template per status change, branding comes from the pack overlay, and email is
  rate-limited.
- **An audit trail** of every sign-in, view, upload, message and notification.

It runs inside the pack app, under the app runtime contract: web, API and the app's own
Postgres. It is never part of the BOSS engine.

```
packs/shared/customer-portal/
  overlay-fragment.json   the overlay keys a pack merges into its overlay_schema
  schema.sql              the portal's tables, in the pack app's Postgres
  server/                 node ESM, no dependencies
    provider.mjs          the status-provider interface + projection to the customer shape
    providers/            disputes and claims stubs (synthetic) until the packs' APIs land
    portal.mjs            sign-in, sessions, access control, uploads, messages, notify()
    http.mjs              the HTTP API (node:http handler; Express: app.use(handler))
    store.mjs             createPgStore (production) and createMemoryStore (tests, stubs)
    templates.mjs         the G13-shaped email templates
    config.mjs            the portal_* overlay keys, clamped to safe ranges
  web/                    React: PortalApp.tsx, api.ts, portal.css
  tests/                  vitest (server in node, web in happy-dom) + the Postgres bridge
```

## The status-provider interface

The pack implements the interface once, over its own API or tables. The full contract is at the
top of `server/provider.mjs`:

| Member | Returns |
| --- | --- |
| `kind`, `labels` | `"dispute"` with `{item: "dispute", items: "disputes"}`, and so on |
| `statuses` | `[{key, label, customer_text, terminal?}]`: every status, in the words a customer reads |
| `findCustomerByContact(email)` | `{customer_id, email}` or `null` |
| `getCustomer(customer_id)` | `{customer_id, email}` or `null` |
| `listItems(customer_id)` | `[{ref, title, status, updated_at}]` |
| `getItem(ref)` | `{ref, customer_id, title, status, opened_at, updated_at, timeline, requested_documents, messages}` |
| `attachDocument(ref, document_id, file)` | the updated document. `file` is `{filename, content_type, size, sha256, bytes}` |
| `postMessage(ref, {body})` | the new message |

- **A provider may return more than this.** The portal projects every item through an
  allow-list (`projectItem`), so staff-only fields never reach a customer. Examples are network
  reason codes, fraud flags, reserves and adjuster notes.
- **Run `providerFindings(provider)` in the pack's tests.** It names every gap at once.
- **The stubs** are `createDisputesStub()` and `createClaimsStub()`. Both conform, and they use
  synthetic `example.test` customers. They also carry the hooks a pack workflow performs:
  `setStatus`, `requestDocument` and `addTeamMessage`. Each returns the event to pass to
  `portal.notify()`. Swap in a real provider when `feat/p4-disputes` or `feat/p4-claims` lands
  its API, and keep the statuses' customer words with the pack.

## Embedding it in a pack

1. **Overlay keys.** Merge `overlay-fragment.json` into the pack's `boss-pack.yaml`
   `overlay_schema`, section by section. Every key starts with `portal_`, so none collides with
   the pack's own keys. After that, the onboarding agent customizes the portal like any other
   key. `engine/tests/packs/test_customer_portal_overlay_fragment.py` proves that the merged
   manifest validates and seals.

   | Section | Keys |
   | --- | --- |
   | `branding` | `portal_org_name`, `portal_logo_url` (https only), `portal_primary_color` (must give AA contrast with white text), `portal_support_email` |
   | `limits` | `portal_link_ttl_minutes` (15), `portal_code_max_attempts` (5), `portal_session_idle_minutes` (30), `portal_session_max_hours` (12), `portal_sign_in_per_contact_per_15min` (5), `portal_sign_in_per_ip_per_15min` (30), `portal_email_per_item_per_hour` (3), `portal_upload_max_mb` (10) |
   | `rules` | `portal_email_notifications` (true; in-app notifications are always kept) |

   **Every limit is clamped to a safe range.** For example, a link lives at most 60 minutes and
   gets at least 1 code attempt. An overlay can tune a protection but cannot switch it off.

2. **Tables.** Apply `schema.sql` with the pack app's migrations. It is idempotent, and every
   table is prefixed `portal_`.

3. **Server.** Wire the portal into the pack app like this:

   ```js
   import { createEmail } from "./email/routes.mjs";               // the G13 email set
   import { createPortal, createPortalHandler, createPgStore, portalTemplates, portalConfig, emailTheme }
     from "../shared/customer-portal/server/index.mjs";

   const provider = createDisputesProvider(/* the pack's own API */);
   const cfg = portalConfig(effectiveConfig);                       // GET /v1/solution-packs/{id}/status
   const email = createEmail(emailConfig, { templates: portalTemplates(provider),
     theme: emailTheme(cfg.branding), markUserVerified: async () => {} });
   const portal = createPortal({ provider, store: createPgStore({ query: (q, p) => pool.query(q, p) }),
     mailer: email, secret: process.env.PORTAL_SECRET, baseUrl: process.env.APP_BASE_URL, effectiveConfig });
   app.use(createPortalHandler(portal));                            // /portal/api/*
   // In the pack's workflow, after a transition:
   await portal.notify({ ref, event: "status_changed", to: newStatus, at: transitionedAt });
   ```

   - **The mailer** is G13's own `email.send(template, {to, vars, dedupeKey})`. Portal mail
     therefore uses the app's transport, outbox, retries and local mail catcher.
   - **`PORTAL_SECRET`** is at least 32 characters, and the app's secret store holds it.
   - **`notify()`** takes `status_changed`, `document_requested` or `message_received`.
   - **Proxy.** Behind a proxy, pass `{ trustProxy: true }` to `createPortalHandler`, so the
     per-IP limits use the client's address.

4. **Web.** Render `<PortalApp api={httpApi()} token={tokenFromUrl} onTokenUsed={dropTokenFromUrl} />`
   and import `web/portal.css`. The emailed link opens `/portal/sign-in?token=…`. Only the
   page's **Continue** button spends the token, so a mail scanner that prefetches the link
   cannot use it up.

## The HTTP API (`/portal/api`)

| Route | What it does |
| --- | --- |
| `GET /branding` | the overlay branding and the item nouns (public) |
| `POST /sign-in {contact}` | emails a link and a code; always `202` with the same body, whoever asks |
| `POST /sign-in/link {token}`, `POST /sign-in/code {contact, code}` | sets the session cookie |
| `POST /sign-out` | ends the session |
| `GET /items`, `GET /items/:ref` | the customer's own items; anyone else's is `404`, the same as a missing one |
| `POST /items/:ref/documents/:id {filename, content_type, data_base64}` | uploads a requested document |
| `POST /items/:ref/messages {body}` | sends a message to the team |
| `GET /notifications`, `POST /notifications/:id/read` | the in-app notifications |

## Security

- **Sign-in tokens.** A link token is 32 random bytes and the code is 6 digits; one email carries
  both. They share one challenge, so using either one spends both. The challenge expires after
  `portal_link_ttl_minutes`. Too many wrong codes burn it.
- **Stored secrets.** The store keeps SHA-256 of the link token and of the session id, and an
  HMAC of the code keyed by `PORTAL_SECRET` (6 digits are too few to store as a plain hash). A
  contact address is kept only as an HMAC. No token, code or address goes into the audit trail.
- **No enumeration.** A sign-in request gets the same answer whether or not the address has a
  case, and the same limits apply either way: per address and per network address, with
  `Retry-After`. Code checks are rate-limited too.
- **Sessions.** The cookie is HttpOnly, `SameSite=Strict` and `Secure`. A session has a sliding
  idle expiry and an absolute expiry.
- **Request forgery.** Every POST must be JSON, which a cross-site form cannot send.
- **Uploads.** Only PDF, JPEG, PNG, HEIC and WebP are accepted, and the magic bytes must match the
  declared type. There is a size cap, the filename is reduced to a base name, and the audit trail
  records the file's SHA-256. An upload goes only to a document the team requested.
- **Email content.** An email carries the status in customer words and a link. It never carries
  amounts, message text, document names or staff fields.
- **Stateless.** Every counter, challenge and session lives in Postgres, so the API runs on
  N workers.

## Tests

CI's web job runs the suite with
`apps/web/node_modules/.bin/vitest run --config packs/shared/customer-portal/vitest.config.mjs`:

- `tests/auth.test.mjs`: link and code expiry, single use, and one spending the other; burning a
  challenge after wrong codes; no enumeration; rate limits; idle and absolute session expiry;
  clamped limits; only hashes stored.
- `tests/access.test.mjs`: over real HTTP. A customer sees, uploads to and messages on only their
  own items, and another customer's item returns the same 404 as a missing one. Staff-only claim
  fields never leave. The suite also covers every route needing a session, refusing a POST that
  is not JSON, upload type and size checks, and notifications scoped per customer.
- `tests/notifications.test.mjs`: the templates are a valid G13 set, one per status of each pack,
  and render through G13's own `render()`. It also covers escaping, overlay branding and the
  contrast guard; in-app always and email rate-limited per item per hour; deduplication; the
  email switch; a failing mail server; and no case detail in email.
- `tests/provider.test.mjs`: both stubs conform, and `providerFindings` names every gap.
- `tests/store.test.mjs`: the store contract on the memory store.
  `engine/tests/packs/test_customer_portal_pg_store.py` runs the same contract on the Postgres
  store, in CI's P0 tier. It runs the store's real SQL on a real Postgres, with the queries
  bridged over stdio (`tests/pg-bridge.mjs`), so no node `pg` package is needed.
- `tests/web/portal-app.test.tsx`: the web app over the real portal logic. It covers sign-in by
  code and by link (the link works once), the customer's own items only, the status timeline,
  upload, messages and updates. Every screen passes the structural a11y checks in
  `tests/web/a11y.ts`: labels, names, alt text, one h1, no skipped heading levels, unique ids,
  ARIA references and a main landmark. The CSS keeps AA contrast in light and dark, 44 px
  targets, a visible focus ring and reduced motion.

Run it locally the same way: `nice -n 10 apps/web/node_modules/.bin/vitest run --config packs/shared/customer-portal/vitest.config.mjs`.
