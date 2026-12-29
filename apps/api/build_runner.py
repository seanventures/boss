"""The build-runner service (boss_engine.services.build_runner, Phase 0b-A).

    python -m apps.api.build_runner                  serve (the compose `build-runner` command)
    python -m apps.api.build_runner status [--idle]  what runs; --idle exits 0 when nothing does
    python -m apps.api.build_runner drain            start no new build (an upgrade swaps it)
    python -m apps.api.build_runner undrain
"""
from __future__ import annotations

from boss_engine.services.build_runner import main

if __name__ == "__main__":
    raise SystemExit(main())
