"""BOSS on Windows: host Python writes LF, like it does on Linux and macOS.

Only the shim in scripts/install/windows/bin/python3 puts this directory on PYTHONPATH, so it
applies to the installer's and the `boss` command's own helpers and nothing else.

Windows Python translates "\\n" to "\\r\\n" on text output. The bash scripts read that output
with `$(...)` and `grep`, and write .env files that Docker Compose and the containers read, so
a stray "\\r" turns `prod` into `prod\\r` and a key into a different key. Text written to
stdout, stderr and files opened for writing without an explicit `newline=` therefore uses "\\n".
Reading is unchanged (universal newlines).
"""

import builtins
import io
import os
import sys

if os.name == "nt":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(newline="\n")
        except (AttributeError, ValueError):
            pass

    _real_open = io.open

    def _lf_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None,
                 closefd=True, opener=None):
        if newline is None and "b" not in mode and any(flag in mode for flag in "wax+"):
            newline = "\n"
        return _real_open(file, mode, buffering, encoding, errors, newline, closefd, opener)

    builtins.open = _lf_open
    io.open = _lf_open
