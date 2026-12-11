# Release notes: not yet released

Lines for the next release's notes, folded into `RELEASE_NOTES_<version>.md` when it is cut.

## Upgrade notes

- **The API now runs several worker processes** (BOSSAPP-1642). `BOSS_API_WORKERS` defaults to `auto`: the container's cores, held to the database connection budget and to about 2 GB of memory per worker. The API says at start how many it serves and why. To go back to one worker, set `BOSS_API_WORKERS=1` and restart the API.
- **Operation Vigil run content follows `run_content:read`** (BOSSAPP-1675). Every holder of `run_content:read` in a project, including service accounts and custom roles that carry it, can also open Operation Vigil run content there: a run's manifest and its files (reports, findings, metric aggregates). Each opening is audited (`vigil.content.read`). Runs whose regions include a restricted region group also need `vigil:restricted_read`.
