# The app runtime contract

Every app BOSS builds, previews or tests runs under the same contract: which ports it may bind, where its database is, how it says it is healthy, and what BOSS checks back. The build agents read the same contract in their instructions (`app_runtime_contract.CONTRACT_INSTRUCTION`), so the code they write follows it.

## What the app is given

| Variable | What it is |
|---|---|
| `PORT` | The one public port. The web server binds `0.0.0.0:$PORT`. BOSS probes it and proxies the preview to it. |
| `HOST` | `0.0.0.0`. |
| `BOSS_SANDBOX_LOOPBACK_PORT_START`, `BOSS_SANDBOX_LOOPBACK_PORT_END` | The internal ports, an inclusive slice that is usually 10 ports wide. Internal services (an API behind the web app, a worker's port) bind `127.0.0.1` on one of these. |
| `DATABASE_URL` (plus `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`) | The app's own Postgres, set when the app needs one. A build gets a throwaway database for its own run. A preview gets a database of its own, made when the preview starts and dropped when it stops. A preview never uses the build's database. |
| `BOSS_APP_RUNTIME_CONTRACT` | The contract's version, currently `1`. |

**Every other fixed loopback port is refused.** The sandbox's network fence lets an app reach its own `$PORT` and its internal slice. A hard-coded `4100`, `5000` or `8080` fails with `ECONNREFUSED`. Read the port from the environment and keep a fallback for runs outside BOSS:

```sh
API_PORT="${BOSS_SANDBOX_LOOPBACK_PORT_START:-4100}"
```

**A test's own random port works.** A test that binds an ephemeral port on `127.0.0.1` and connects to it (`listen(0)`, supertest, Playwright's `webServer`) is allowed. The fence lets a run open loopback connections to the kernel's ephemeral range (`net.ipv4.ip_local_port_range`) on `127.0.0.1` and `::1` only. It refuses any answer from a listener that another run or BOSS itself owns, and that connect is refused at once, without hanging. Bind such listeners to `127.0.0.1`, not `0.0.0.0`: the container's own address stays refused. An operator can turn this off with `BOSS_SANDBOX_EPHEMERAL_PORTS=off`, or set the range with `LOW-HIGH`.

When BOSS sees a refused connect in an app's output, it names the cause in the preview's log and in its failure (`port_refused`). It says whether the port was outside the allowed set (the fence refused it) or inside it (nothing was listening). It does the same for a preview's test run.

## What the app declares

Next to `boss.preview.command`, in the app's directory:

- **`boss.preview.services`** (optional, JSON) lists each internal service and how to check it:

  ```json
  [
    {"name": "api", "port_env": "BOSS_SANDBOX_LOOPBACK_PORT_START",
     "health": "/healthz", "ready": "/readyz"}
  ]
  ```

  - **Port:** set exactly one of `port` (a number), `port_env` (the variable that holds it) or `port_offset` (an offset into the internal slice).
  - **Routes:** set at least one of `health` and `ready`. `ready` should check the database.

- **`boss.preview.seed`** (optional) is one shell command that BOSS runs against the preview's fresh database before the app starts, for example `npm run migrate && npm run seed`. The start command can do the same itself.

- **`boss.preview.health` and `boss.preview.ready`** (optional) give the web server's own health and ready paths. Without them, BOSS checks `/`.

## What BOSS checks

- **At start:**
  - BOSS waits for `$PORT` and the web server's health path.
  - It then checks every declared service's `health` and `ready` route, giving a service that is still starting up to `BOSS_PREVIEW_SERVICES_WAIT` seconds (30 by default).
  - A declared service whose port is outside the allowed set counts as failing even if it answers. BOSS can reach that port, but the app's own connects to it are refused.
- **While it runs:** BOSS checks every declared service again on each reaper tick and reads the preview's log for refused connects. A failing check marks the preview **degraded**, with the reasons, on the preview's `health` field (`GET /v1/previews/{id}` and the previews list). It also emits `app_preview.degraded`, and `app_preview.recovered` when the checks pass again. The preview keeps running.

`GET /v1/previews/{id}` returns the preview under the id its start returned. Its log file, its sandbox and its database carry that same id.

## How a multi-service app should behave

- **One public port.** Only the web server binds `$PORT`. Start it in a way that BOSS can wait for, even while the API is still starting.
- **Exit when a child exits.** A start command that runs several processes exits when any of them exits (`wait -n`, never `wait $WEB $API`). Without that, a dead API sits under a live web server.
- **Survive a dropped database connection.** A pool has an error handler (in node-postgres, `pool.on('error', …)`), and a dropped connection is reconnected on the next query. It never crashes the process.

### Data-driven pages (Next.js)

`next build` runs before the API is up. A page that fetches the API during prerendering either fails the build or bakes an error page into `/`.

- Make pages that read the API dynamic: `export const dynamic = 'force-dynamic'`, or `fetch(url, { cache: 'no-store' })`.
- Render a clear "unavailable" state when the API does not answer, rather than throwing.
- Prerender only pages that need no API.

A preview whose build failed prerendering a page fails as **`prerender_needs_api`**, with the page named.

## Failure kinds

| `failure_kind` | Meaning |
|---|---|
| `port_refused` | A loopback connect was refused: the port is outside `$PORT` and the internal slice, or nothing listened on it. |
| `prerender_needs_api` | `next build` failed prerendering a page that reads the API. |
| `migration_needed` | The database needed migrating, or `boss.preview.seed` failed. |
| `no_page_at_root`, `no_health_route`, `port_timeout`, `boot_crash` | These are unchanged. See the preview's log. |
