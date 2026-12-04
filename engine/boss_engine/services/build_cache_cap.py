"""THE FLAG THAT CAPS DOCKER'S BUILD CACHE — one place for the engine (prune.sh and the host
steward, which run without the engine, apply the same rule).

`docker builder prune --keep-storage N` was the cap ("keep at most N of cache"). Since BuildKit
and buildx 0.17 (Docker 27.3+) the cap is `--max-used-space N`, and the old flag is a deprecated
alias of `--reserved-space`: a FLOOR, which bounds nothing. The flag a Docker lists in its own
`builder prune --help` wins; an older Docker without it keeps the old flag, its cap.
engine/tests/test_the_cache_cap_flag_bounds_the_cache.py guards that nothing else names it.
"""
from __future__ import annotations

import subprocess
from typing import Callable, Optional, Sequence

CAP_FLAG = "--max-used-space"
#: The cap on a Docker older than BuildKit 0.17 (only here, prune.sh and steward.py name it).
LEGACY_CAP_FLAG = "--keep-storage"


def cap_flag(prune: Sequence[str] = ("docker", "builder", "prune"),
             runner: Optional[Callable[..., object]] = None) -> str:
    """Ask the CLI (`<prune> --help`) which flag caps the cache; the legacy one when it cannot say."""
    run = runner or (lambda argv, **kw: subprocess.run(argv, capture_output=True, text=True, **kw))
    try:
        res = run([*prune, "--help"], timeout=30)
        listed = f"{getattr(res, 'stdout', '') or ''}{getattr(res, 'stderr', '') or ''}"
    except Exception:  # noqa: BLE001 — cannot tell: the flag every Docker accepts
        listed = ""
    return CAP_FLAG if CAP_FLAG in listed else LEGACY_CAP_FLAG


def shell_cap_flag(prune: str = "docker builder prune") -> str:
    """The same choice as POSIX shell text, for a command run on another machine."""
    # `(pattern)`: a bare `pattern)` inside $( ) ends the substitution early in some shells.
    return (f'"$(case "$({prune} --help 2>&1)" in (*{CAP_FLAG}*) echo {CAP_FLAG} ;; '
            f'(*) echo {LEGACY_CAP_FLAG} ;; esac)"')


def advice(command: str, gb: float) -> str:
    """`<command> --max-used-space Ngb`, and the older Docker's spelling, for a person to run."""
    return (f"`{command} {CAP_FLAG} {gb:g}gb` (on Docker older than 27.3: "
            f"`{command} {LEGACY_CAP_FLAG} {gb:g}gb`)")
