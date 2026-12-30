"""The Phase 0 exit gate, measured: a soak and restart-drill harness that drives an INSTALLED BOSS
through its real API on the scripted engine (no model, no spend).

    tests/soak/soak.py preflight            what the install supports (scripted engine, resources)
    tests/soak/soak.py run --mode short     30-60 min (CI / nightly)
    tests/soak/soak.py run --mode full      24 h (the laptop gate)
    tests/soak/soak.py drill api-restart | lease-expiry | runner-kill | all
    tests/soak/soak.py report RUN_DIR       re-judge a timeline against the gate

Pieces: api.py (the API, signed in once per process), docker.py (the install's containers),
sampler.py (one sample a minute), driver.py (builds and previews in a loop), drills.py (the three
restart scenarios), gate.py (pass/fail against the exit gate, from the timeline alone).
"""
