"""Generate a short-lived workstation code and copy it without exposing it in logs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time


def state_dir():
    directory = Path.home() / ".local/share/boss-personal-mcp"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("The companion directory must be private to your OS account.")
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--copy", action="store_true", help="Copy a fresh pairing code to the local clipboard")
    args = parser.parse_args()
    copier = next((path for name in ("pbcopy", "wl-copy", "xclip") if (path := shutil.which(name))), None)
    if args.copy and not copier:
        parser.exit(2, "Clipboard unavailable. Run boss mcp pair in an interactive terminal.\n")
    if not args.copy and not sys.stdout.isatty():
        parser.exit(2, "Run in a terminal or use --copy.\n")
    code = secrets.token_urlsafe(24)
    directory = state_dir()
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as f:
        try:
            json.dump({"digest": hashlib.sha256(code.encode()).hexdigest(), "expires": time.time()+300}, f)
            f.flush()
            os.replace(f.name, directory / "pairing-request.json")
        finally:
            Path(f.name).unlink(missing_ok=True)
    if args.copy:
        command = [copier, "-selection", "clipboard"] if Path(copier).name == "xclip" else [copier]
        subprocess.run(command, input=code.encode(), check=True)
        print("Pairing code copied. Paste it in BOSS Companion within five minutes.")
    else:
        print(code)


if __name__ == "__main__":
    main()
