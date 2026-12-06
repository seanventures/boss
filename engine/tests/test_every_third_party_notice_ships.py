"""Every third-party notice in the tree is listed, and ships wherever its content ships
(BOSSAPP-1566).

THE INCIDENT. 283 Agency agent templates and 299 playbooks were adapted from an MIT project and
shipped with their attribution in `packages/specpack/agents/agency/NOTICE.md`, but
THIRD-PARTY-NOTICES.md (the index the Community export and the release packages carry) had no
row for them. Nothing checked the two against each other, so an export could drop the MIT
attribution and every test still passed. The sandbox's vendored moby seccomp profile was in the
same state.

THE RULE, for the class rather than the instance:
  1. every committed NOTICE file outside `third_party/notices/` is linked from
     THIRD-PARTY-NOTICES.md, or is byte-identical to a retained copy that is;
  2. every file THIRD-PARTY-NOTICES.md links to exists;
  3. a notice that sits inside a tree the Community image copies is not excluded from that
     image by .dockerignore — the attribution ships wherever the licensed content ships.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INDEX = ROOT / "THIRD-PARTY-NOTICES.md"
RETAINED = "third_party/notices/"


def _committed_notices() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.splitlines()
    return sorted(p for p in out
                  if Path(p).name in ("NOTICE", "NOTICE.md", "NOTICE.txt")
                  and not p.startswith(RETAINED) and "node_modules/" not in p)


def _linked() -> set[str]:
    return {m for m in re.findall(r"\]\(([^)#\s]+)\)", INDEX.read_text(encoding="utf-8"))
            if "://" not in m}


def _image_trees() -> list[str]:
    dockerfile = (ROOT / "Dockerfile.community").read_text(encoding="utf-8")
    return re.findall(r"^COPY (?!--)(\S+) \./", dockerfile, flags=re.MULTILINE)


def _ignored(path: str) -> bool:
    patterns = [line.strip() for line in (ROOT / ".dockerignore").read_text().splitlines()
                if line.strip() and not line.startswith("#")]
    hit = False
    for pattern in patterns:
        negate = pattern.startswith("!")
        pat = pattern[1:] if negate else pattern
        pat = pat.rstrip("/")
        parts = path.split("/")
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        if any(fnmatch.fnmatch(p, pat) or fnmatch.fnmatch(p, pat.replace("**/", "")) for p in prefixes):
            hit = not negate
    return hit


def test_the_agency_templates_have_their_row():
    text = INDEX.read_text(encoding="utf-8")
    assert "msitarzewski/agency-agents" in text
    assert "packages/specpack/agents/agency/NOTICE.md" in _linked()
    assert "MIT" in text.split("msitarzewski/agency-agents", 1)[1].split("\n", 1)[0]


def test_every_committed_notice_is_listed():
    linked = _linked()
    retained = {(ROOT / p).read_bytes(): p for p in linked
                if p.startswith(RETAINED) and (ROOT / p).is_file()}
    missing = [p for p in _committed_notices()
               if p not in linked and (ROOT / p).read_bytes() not in retained]
    assert not missing, (
        f"{missing}: a third-party NOTICE with no row in THIRD-PARTY-NOTICES.md. Add the "
        "component, its terms and a link to the notice.")


def test_every_linked_notice_exists():
    absent = sorted(p for p in _linked() if not (ROOT / p).exists())
    assert not absent, f"THIRD-PARTY-NOTICES.md links to files that do not exist: {absent}"


def test_a_notice_ships_wherever_its_content_ships():
    trees = _image_trees()
    assert "packages/specpack" in trees, "the Community image no longer copies the specpack"
    assert "THIRD-PARTY-NOTICES.md" in trees
    shipped = [p for p in _linked() | set(_committed_notices())
               if any(p == t or p.startswith(t.rstrip("/") + "/") for t in trees)]
    assert "packages/specpack/agents/agency/NOTICE.md" in shipped
    dropped = sorted(p for p in shipped if _ignored(p))
    assert not dropped, f".dockerignore drops attribution the image's content needs: {dropped}"


def test_the_ignore_check_sees_an_ignored_path():
    # The checker itself: a path .dockerignore names is reported, so the test above can fail.
    assert _ignored("apps/web/tests/anything.tsx")
    assert not _ignored("packages/specpack/agents/agency/NOTICE.md")
