#!/usr/bin/env python3
"""Reject a promoted tenant file whose url/jwks_url values still name a
rejected host substring, independent of YAML style (block, flow, or
folded). Unlike a line-anchored grep, this parses the document so a flow
map ({url: "https://staging:9001"}) or folded scalar is still caught, and
checking only url:/jwks_url: VALUES (not free text) means a tenant whose
name or description happens to contain the rejected word is not wrongly
rejected.

Usage: check_promoted_urls.py <file.yaml> <rejected-substring> [...]
Exit 0 if no url/jwks_url value contains any rejected substring; exit 1
and name every offending field otherwise.
"""
import sys

import yaml


def find_url_fields(node, path=""):
    fields = []
    if isinstance(node, dict):
        for key, value in node.items():
            child_path = f"{path}.{key}" if path else str(key)
            if key in ("url", "jwks_url") and isinstance(value, str):
                fields.append((child_path, value))
            else:
                fields.extend(find_url_fields(value, child_path))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            fields.extend(find_url_fields(item, f"{path}[{i}]"))
    return fields


def main(argv):
    if len(argv) < 3:
        print("usage: check_promoted_urls.py <file.yaml> <rejected-substring> [...]", file=sys.stderr)
        return 2
    path, rejected = argv[1], [s.lower() for s in argv[2:]]
    with open(path, "r", encoding="utf-8") as f:
        doc = yaml.safe_load(f)

    violations = []
    for field_path, value in find_url_fields(doc):
        lowered = value.lower()
        for substr in rejected:
            if substr in lowered:
                violations.append((field_path, value, substr))
                break

    if violations:
        for field_path, value, substr in violations:
            print(
                f"promote: {path}: {field_path} still contains rejected host substring "
                f"{substr!r}: {value}",
                file=sys.stderr,
            )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
