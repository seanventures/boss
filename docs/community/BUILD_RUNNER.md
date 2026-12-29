# The build runner

When you restart, upgrade or redeploy BOSS's api container, the builds that are running keep
running. They don't run in the api container. They run in the `build-runner` service, which uses
the same image but a different command (`python -m apps.api.build_runner`).

## How it works

- The worker leases a job and sends it to the api's step endpoint, as before. The job can be
  `code.task`, `discovery.run`, `self_fix.build` or `investigation.run`.
- The api writes a request into a folder it shares with the runner: the
  `boss_community_build_hosts` volume at `/var/lib/boss/build-hosts`. Only the `boss` user can
  read it.
- The runner starts a build host for the request. This is the same pipeline, with the same
  claims, fencing, checkpoints and resume. The runner checks in every second and says the build
  host is alive.
- The build host writes its answer into the shared folder, and the api returns it to the worker.

A request holds identifiers only: the job kind, the job's id, and the lease's ids and tokens. The
api signs each request with a key derived from the vault master key, which both containers mount
and the shared folder never holds. The runner checks every request before it starts anything:
the name, the kind, the patterns of the id and lease, and the signature. It refuses, logs and
removes any request that fails a check (`build_request_refused` in its log), so whoever can write
to the folder still can't start work. The build host's command line is fixed
(`python -m apps.api.build_host`). The job reaches it on stdin, and anything else the job needs,
such as a self-fix's note, comes from the database.

The api is still the control plane. Admission and leases work as before, and so do the stage
protocol and the run's claim.

The runner uses the same sandbox boundary as the api. It runs the image's entrypoint and starts
as root with `NET_ADMIN`, but only long enough to fence the sandbox uids' network. Then it
becomes `boss` for good. It publishes no port. It never holds the database owner's credential,
so it can't run a migration.

## What happens when

| Event | What happens |
|---|---|
| The api container restarts | The build keeps running. The worker waits for the api, then asks again under the same lease. Its request has the header `X-Boss-Rejoin: 1`, so it only joins the build and gets the build's own answer. No attempt is spent. |
| A job is delivered again under a new lease (the old lease ran out) | The new request joins the running build instead of starting a second one. The attempt it took is given back (the `job.rejoined` event), and the request on disk takes the live lease. |
| The build runner is killed | Requests stay on disk. When the runner comes back, it starts each unfinished request again, and the build resumes from its checkpoint. A request that has started 3 times without finishing is answered as a crash. |
| The machine sleeps | Nothing is lost. The waiting request keeps waiting, for up to 30 minutes of runner silence (`BOSS_BUILD_RUNNER_WAIT_SECONDS`), and a delivery under a new lease joins the build. |
| A build host dies without answering (killed, or out of memory) | The runner answers it as a crash and ends what it left behind. The worker's retry resumes the build. |
| The runner is not running | The build falls back to a build host in the api container and says so. |

Previews still run in the api container, which serves the preview origin. A build host hands
its auto-preview back to the api, and the api starts the preview once the build answers.

## Upgrades

The runner has its own compose profile (`build-runner`), so a plain `docker compose up -d`
never recreates it. `install.sh` (and so upgrades), `boss update` and `remote.sh update` all call
`scripts/install/build_runner.sh swap`:

- **The runner is not running:** it starts.
- **Nothing is running in it:** it is recreated now, on the new image.
- **Builds are running:** the runner is drained, so it starts no new build, and new requests
  wait on disk. It is recreated in the background once its builds finish, or after
  `BOSS_BUILD_RUNNER_SWAP_HOURS` (2 by default) at the latest. In the second case, the builds
  still running resume from their checkpoints in the new runner. The background swap logs to
  `.boss/build-runner-swap.log`.

To see what is running, run:

```bash
bash scripts/install/build_runner.sh status -- docker compose -f scripts/install/community-compose.yml --env-file .env
```

## Settings

| `.env` | Meaning |
|---|---|
| `BOSS_BUILD_HOST` | `runner` (or empty, the default): in the build runner. `detached`: a build host in the api container, which only survives an API worker kill. `off`: inside the API request. |
| `BOSS_BUILD_RUNNER_MEM_LIMIT` | A cap on the runner container's memory. `0`, the default, means no cap. Admission still holds builds until there is room. |

quick.fix jobs keep the quick lane's own reserved slot. Their step is only an admission answer,
so nothing long runs in the request.
