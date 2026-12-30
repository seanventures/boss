"""The Phase 0 exit gate, measured: a soak and restart-drill harness that drives an INSTALLED BOSS
through its real API on the scripted engine (no model, no spend).

    tests/soak/soak.py enable [--install D] the scripted-engine overlay on EVERY build-executing
                                            service (api, worker, build-runner, runner), no model
                                            credential reachable; refused during a heavy run
    tests/soak/soak.py preflight            what the install supports (scripted engine in every
                                            executor, no reachable model, owner signed in)
    tests/soak/soak.py run --mode short     30-60 min (CI / nightly)
    tests/soak/soak.py run --mode full      24 h (the laptop gate)
    tests/soak/soak.py drill api-restart | lease-expiry | runner-kill | all
    tests/soak/soak.py report RUN_DIR       re-judge a timeline against the gate
    tests/soak/soak.py disable [--install D] the install back on its own configuration

Pieces: api.py (the API, as the local owner, signed in once per process), overlay.py (which
compose services execute builds, derived from the compose file, and the overlay + compose
commands for them), guard.py (the no-paid-model check, at preflight and before every build),
docker.py (the install's containers),
sampler.py (one sample a minute), driver.py (builds and previews in a loop), drills.py (the three
restart scenarios), gate.py (pass/fail against the exit gate, from the timeline alone).
"""
