# complex-retail: the complex-app gate's golden app

A small store with the shape of Marquee Retail's: an npm-workspaces monorepo (`store/`) with

- `apps/api`: a Node HTTP API on PostgreSQL (`pg`, `DATABASE_URL`), `/healthz`, `/readyz` (the
  database answers) and `/api/products`;
- `apps/web`: a Next.js storefront that renders the catalogue at `/` and is healthy at `/healthz`
  only while the API can answer from its database;
- `packages/shared`: `formatPrice`, used by both;
- `db/migrations` (numbered SQL, applied once each) and `db/seed/products.json`;
- a root `boss.preview.command` (migrate, seed, the API on the run's first loopback port, then
  `next build` / `next start` on `$PORT`), `boss.preview.app` (`node:apps/web`) and
  `boss.preview.health` (`/healthz`);
- `node --test` unit tests and a Playwright suite under `e2e/`.

`design.txt` is the plan the scripted engine answers for it (BOSS_SCRIPTED_DESIGN): it names all
three packages and `database: postgres`.

It is a known-good app: every failure `scripts/e2e-gate.sh complex_app` reports on it is BOSS's
(tests/e2e/gate/complex_app.py). Do not "fix" the app to make the gate pass; `package-lock.json`
pins what the gate installs.
