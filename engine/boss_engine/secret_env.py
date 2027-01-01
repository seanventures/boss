"""Read an install secret from the environment or from the file its ``NAME_FILE`` names.

A Community install keeps its generated secrets in files, not in ``.env``
(scripts/install/env_secrets.py, THREAT_MODEL R11). Compose sets ``NAME_FILE`` to the copy on the
``boss_community_install_secrets`` volume (root:boss 0440, unreadable by sandbox uids). Every
service reads these secrets through :func:`get`. A value set directly in the environment still
wins, so an older ``.env`` with the value inline keeps working until its next update moves it.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

#: Must equal scripts/install/env_secrets.py FILE_BACKED (guard: scripts/tests/test_env_secret_files.py).
FILE_BACKED: tuple[str, ...] = (
    "BOSS_KMS_MASTER_KEY",
    "BOSS_KG_MCP_HTTP_TOKEN",
    "BOSS_CONSOLE_SESSION_SECRET",
)


class SecretFileUnreadable(RuntimeError):
    """``NAME_FILE`` names a file that exists but cannot be read. This is never read as 'unset'."""


def get(name: str, env: Optional[Mapping[str, str]] = None) -> str:
    """NAME's value: the environment's, else the contents of ``NAME_FILE``, else ''.

    An absent file is ''. The volume copy is removed when the install has no such secret.
    A file that exists but cannot be read raises :class:`SecretFileUnreadable`. A master key
    read as '' would be replaced, and that would strand every secret encrypted with it."""
    source = os.environ if env is None else env
    inline = (source.get(name) or "").strip()
    if inline:
        return inline
    path = (source.get(f"{name}_FILE") or "").strip()
    if not path:
        return ""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError as error:
        raise SecretFileUnreadable(f"{name}_FILE is not readable by this process ({type(error).__name__})") from error
