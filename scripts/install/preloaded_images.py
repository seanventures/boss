#!/usr/bin/env python3
"""The images an install would build, for an install that must not build them (air-gapped).

    docker compose ... config --format json | python3 scripts/install/preloaded_images.py \
        [--profile NAME]...

Prints one image reference per line: the `image:` of every service scripts/install/build_order.py
would build for these profiles (each image once). install.sh, with BOSS_PRELOADED_IMAGES=1, checks
that each is already loaded (deploy/airgap/import-images.sh) and then skips the network preflight
and the image build, so the install makes no outbound call; a missing image stops the install
with its name instead of falling back to a build that would reach out.

Never prints the configuration (it holds resolved credentials). Exit 2 on a malformed config.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_order import order  # noqa: E402


def images(services: dict, profiles: set[str]) -> list[str]:
    out: list[str] = []
    for name, _family in order(services, profiles):
        image = str(services[name].get("image") or "").strip()
        if image and image not in out:
            out.append(image)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        services = json.load(sys.stdin)["services"]
    except (ValueError, KeyError, TypeError):
        print("The Compose configuration could not be read as JSON. Check it with: docker compose "
              "config", file=sys.stderr)
        return 2
    for image in images(services, set(args.profile)):
        print(image)
    return 0


if __name__ == "__main__":
    sys.exit(main())
