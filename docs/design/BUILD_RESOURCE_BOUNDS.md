# Hard resource bounds for build workloads (design, not built)

Enterprise validation, a 4-CPU / 8 GiB Colima VM: one Codex process ran several Node test
subprocesses inside the API container at 372% CPU and 1.6 GiB. On the laptop, one self-fix's
pytest took 2 GB in the same container. On a 16 GB machine, builds and self-fix runs must never
starve the control plane, or the database it shares the VM with.

## What bounds them today

| Bound | Where | What it does |
|---|---|---|
| CPU and IO priority | `scheduling.low_priority`: every agent, command, self-fix pytest and preview build | `nice 19` plus `ionice -c 3`, inherited by children such as Node test runners. Under contention the API preempts the build. With idle CPU the build uses it, which is the 372% that was observed. |
| OOM order | `owned_process._make_first_to_go`, compose `oom_score_adj: -500` for uvicorn | Workloads run at `+500`, so when memory runs out the kernel kills a build, not the API or Postgres (-900). |
| Admission | `heavy_slot`, `workload_profiles.request_mb` | A heavy job starts only with its request free, and one heavy slot by default. |
| Whole envelope | compose `mem_limit: ${BOSS_API_MEM_LIMIT:-0}` | Off by default. When set, it caps the API container: control plane plus every build. |

What is missing is a hard per-run cap. `workload_profiles.DEFAULTS["code.task"]` already says
3072 MB and 2 CPUs, but only container runs (`container_args`) apply it. Builds in the API
container run as a sandbox uid (`boss-sandbox-exec run <uid>`) with no cgroup of their own.

## Design

Each build workload gets its own cgroup v2 leaf inside the API container.

1. **Delegation.** The API service is created with a private cgroup namespace
   (`cgroupns_mode: private`) and a writable cgroup filesystem for its own subtree. The
   entrypoint, which is still root and is the place where it already fences the sandbox uids'
   network, creates `/sys/fs/cgroup/boss-runs`. It enables `+memory +cpu +pids` in that
   subtree's `cgroup.subtree_control` and moves uvicorn into `/sys/fs/cgroup/boss-api`
   (a cgroup with controllers enabled cannot itself hold processes).
2. **One leaf per run.** `boss-sandbox-exec run <uid>` gains a step before it drops to the
   uid. It creates `boss-runs/<uid>` and writes `memory.max`, `memory.swap.max=0`,
   `cpu.max` (`<cpus*100000> 100000`) and `pids.max` from the run's profile, passed by the
   caller as `--mem MB --cpus N --pids N`. The helper validates the values against fixed
   ceilings. It then writes its own pid to `cgroup.procs`, and every child inherits the leaf.
   `kill <uid>` also removes the leaf. The helper stays the only privileged piece and touches
   no path outside its two roots plus this one subtree.
3. **Profiles.** `owned_process.workload_spawn` passes `workload_profiles.load(kind)`, which
   is EWMA-learned from `memory.peak`. The leaf's `memory.peak` becomes the measurement the
   EWMA reads, replacing today's estimate.
4. **Outcome.** A build that hits `memory.max` is OOM-killed inside its own leaf. Nothing
   else is touched. The run records `oom_in_sandbox` with the peak and the cap, and its
   recovery can raise the profile once. A build at `cpu.max` is throttled. The API keeps its
   cores regardless of niceness.
5. **Fallback.** Without cgroup delegation (an older Docker, or cgroup v1) the helper skips
   step 2 and says so once in `boss doctor`. Today's nice, OOM-order and admission bounds
   still apply.

## Stopgap until then

The installer sets `BOSS_API_MEM_LIMIT` on small hosts, for example 70% of the Docker VM's
memory. The whole API envelope then cannot take the database's memory, and the in-container
OOM order still kills the build first.
