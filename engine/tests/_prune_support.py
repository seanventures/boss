"""prune.sh names its install (2026-12-03): --dir, an --install-id equal to the .env's, and --yes to
remove anything. The tests' fake installs get an id here, and the arguments that name them."""
from __future__ import annotations

import re
from pathlib import Path

TEST_INSTALL_ID = "inst_testprune0000"


def named(install, *, dry: bool = False) -> list[str]:
    """prune.sh's arguments for this fake install; its .env gets an id when it has none."""
    install = Path(install)
    env = install / ".env"
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    found = re.search(r"^BOSS_INSTALL_ID=(\S+)", text, re.M)
    if found:
        install_id = found.group(1).strip("\"'")
    else:
        install_id = TEST_INSTALL_ID
        install.mkdir(parents=True, exist_ok=True)
        env.write_text(text + ("" if not text or text.endswith("\n") else "\n")
                       + f"BOSS_INSTALL_ID={install_id}\n", encoding="utf-8")
    return ["--dir", str(install), "--install-id", install_id, *(["--dry-run"] if dry else ["--yes"])]
