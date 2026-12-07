"""A fake DNS for the CONNECT fence's tests that answers ONLY the names the test owns.

`connect.socket` is the process's one `socket` module, so patching its getaddrinfo patches every
lookup in the process — including the database driver's. The fence asks the database for the
GitHub Enterprise hosts on every decision (connect.ghes_fenced) and, when that read fails,
correctly fences EVERY host. With a narrow fake (`fake(host, port, type=0)`) the driver's own
lookup of its host raised TypeError wherever the database is addressed by NAME (CI's
`localhost`), every host was fenced, and the allow tests went red in CI only — on the laptop the
test database is addressed by IP and never resolved. So: the test's own names come from its
table, the database's host (and localhost) from the real resolver, anything else is unresolvable.
"""
from __future__ import annotations

import os
import socket
import urllib.parse
from typing import Callable, Iterable, Mapping

_REAL = socket.getaddrinfo


def _infra_hosts() -> set[str]:
    hosts = {"localhost"}
    for name in ("DATABASE_URL", "BOSS_DATABASE_URL", "BOSS_TEST_DATABASE_URL"):
        url = os.environ.get(name) or ""
        try:
            host = urllib.parse.urlsplit(url).hostname
        except ValueError:
            host = None
        if host:
            hosts.add(host.lower())
    return hosts


def fake_getaddrinfo(answer: Callable[[str, int], list], owns: Iterable[str] = ()) -> Callable:
    """getaddrinfo that answers `answer(host, port)` for the test's names, the real resolver for
    the database host and localhost, and gaierror for anything else."""
    infra = _infra_hosts() - {h.lower() for h in owns}

    def fake(host, port, *args, **kwargs):
        name = (host.decode() if isinstance(host, bytes) else str(host or "")).lower()
        if name in infra:
            return _REAL(host, port, *args, **kwargs)
        return answer(name, port)

    return fake

