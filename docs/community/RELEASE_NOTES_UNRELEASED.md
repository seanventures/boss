# Release notes: not yet released

Lines for the next release's notes, folded into `RELEASE_NOTES_<version>.md` when it is cut.

## Upgrade notes

- **The API now runs several worker processes** (BOSSAPP-1642). `BOSS_API_WORKERS` defaults to `auto`: the container's cores, held to the database connection budget and to about 2 GB of memory per worker. The API says at start how many it serves and why. To go back to one worker, set `BOSS_API_WORKERS=1` and restart the API.
