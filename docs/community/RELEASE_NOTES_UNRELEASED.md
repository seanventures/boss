# Release notes: not yet released

Lines for the next release's notes, folded into `RELEASE_NOTES_<version>.md` when it is cut.

- **Builds survive an api restart, upgrade or redeploy (Phase 0b-A).** Every long job (builds,
  self-fixes, discovery, investigations) now runs in the new `build-runner` service, apart from
  the api. Restarting the api leaves the build running, and the worker rejoins it without
  spending an attempt. If the runner itself is killed, the build resumes from its checkpoint
  when the runner comes back. An upgrade swaps the runner to the new image only once its builds
  are done. This is on by default (`BOSS_BUILD_HOST=runner`); see
  [BUILD_RUNNER.md](BUILD_RUNNER.md).
