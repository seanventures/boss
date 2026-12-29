"""One value made safe to put in a log line.

A value a caller controls (a path parameter, a request field, a name built from one) can carry
CR/LF or other control characters, and so forge a log line of its own (CodeQL py/log-injection).
`log_safe` turns every control character into a space and bounds the length; use it on such
values in log arguments, never on the format string.
"""
from __future__ import annotations

import re
from typing import Any

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")


def log_safe(value: Any, limit: int = 300) -> str:
    """`value` as one printable line of at most `limit` characters."""
    text = _CONTROL.sub(" ", str(value))
    if len(text) > limit:
        text = text[:limit] + "..."
    return text.replace("\r\n", " ").replace("\n", " ")
