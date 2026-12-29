"""A BINARY FILE SURVIVES A BUILD BYTE-EXACT.

THE CASE (2026-12-28, crun_2d8a7d80, "BOSS proposal update: engine/tests/vigil/fixtures/
egress_cp/*.parquet"): six parquet fixtures were pushed with every non-UTF-8 byte dropped. The
build snapshotted files with `read_text(errors="ignore")` (frozen tests, the mutation probe's
implementation files) and wrote the snapshot back with `write_text`. The round-trip turned each
binary into VALID UTF-8, so the diff's strict decode no longer saw a binary and every commit path
pushed it. Text mode also turned each CRLF into LF.

  - a snapshot is the file's bytes and its restore writes them back exactly;
  - text logic over a snapshot (the mutation plant) never sees a binary;
  - the diff treats valid UTF-8 with a NUL byte as binary (git's own test);
  - commit_change refuses NUL-bearing text before ANY file of the change lands;
  - no snapshot in the build is a dict of `read_text(...)` again (structure guard).

Real files and real git in a temporary directory; no model, no database.
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from boss_engine.services import governed_code_task_service as gov
from boss_engine.services import sandbox, software_factory, workspace_perms as wp

# A parquet-shaped binary: magic, NULs, and every byte value (most are not UTF-8).
BINARY = b"PAR1\x15\x00\x15\xeca\x15\xa4\x02," + bytes(range(256)) * 40 + b"\r\n\x00PAR1"
CRLF_TEXT = b"line one\r\nline two\r\n"


def _lossy_round_trip(path: Path) -> None:
    """What the build used to do: a text-mode, errors="ignore" snapshot written back."""
    path.write_text(path.read_text(errors="ignore"))


def test_the_old_round_trip_corrupts_a_binary_into_valid_utf8(tmp_path):
    # The mechanism, pinned: why the diff's strict decode could not catch it.
    f = tmp_path / "x.parquet"
    f.write_bytes(BINARY)
    _lossy_round_trip(f)
    raw = f.read_bytes()
    assert raw != BINARY
    raw.decode("utf-8")                     # valid UTF-8 now: strict decode passes
    assert b"\x00" in raw                   # ... but the NULs survive, which is what we detect


def test_a_snapshot_restores_binary_and_crlf_files_byte_exact(tmp_path):
    (tmp_path / "fixtures").mkdir()
    (tmp_path / "fixtures" / "a.parquet").write_bytes(BINARY)
    (tmp_path / "t.txt").write_bytes(CRLF_TEXT)
    snap = wp.snapshot_files(tmp_path, ["fixtures/a.parquet", "t.txt", "missing.py"])
    assert set(snap) == {"fixtures/a.parquet", "t.txt"}
    (tmp_path / "fixtures" / "a.parquet").write_bytes(b"tampered")
    (tmp_path / "t.txt").write_text("tampered")
    wp.restore_files(tmp_path, snap)
    assert (tmp_path / "fixtures" / "a.parquet").read_bytes() == BINARY
    assert (tmp_path / "t.txt").read_bytes() == CRLF_TEXT


def test_text_logic_never_sees_a_binary(tmp_path):
    (tmp_path / "a.parquet").write_bytes(BINARY)
    (tmp_path / "b.py").write_bytes(b"def f():\r\n    return 1\r\n")
    texts = wp.snapshot_texts(wp.snapshot_files(tmp_path, ["a.parquet", "b.py"]))
    assert texts == {"b.py": "def f():\r\n    return 1\r\n"}
    assert wp.read_text_or_none(tmp_path / "a.parquet") is None
    assert wp.read_text_or_none(tmp_path / "nope.py") is None
    assert wp.read_text_or_none(tmp_path / "b.py") == texts["b.py"]


def test_the_diff_treats_utf8_with_a_nul_as_binary(tmp_path):
    def git(*a):
        return subprocess.run(["git", *a], cwd=tmp_path, capture_output=True, text=True,
                              check=True).stdout

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "fx.parquet").write_bytes(BINARY)
    (tmp_path / "app.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    box = sandbox.EphemeralSandbox.__new__(sandbox.EphemeralSandbox)
    box.path = tmp_path
    box._repo_files = None
    box.diff_base_sha = git("rev-parse", "HEAD").strip()
    box._git = lambda args, raw=False, **kw: git(*args)
    _lossy_round_trip(tmp_path / "fx.parquet")      # the corrupted fixture, now valid UTF-8
    (tmp_path / "app.py").write_text("x = 2\n")
    paths = {fc.path for fc in box.diff()}
    assert paths == {"app.py"}                       # the binary never ships as text


class _Host:
    def __init__(self):
        self.upserts: list[str] = []

    def upsert_file(self, branch, path, content, msg):
        self.upserts.append(path)
        return "sha"


def test_commit_change_refuses_binary_text_before_any_file_lands():
    host = _Host()
    bad = BINARY.decode("utf-8", errors="ignore")
    with pytest.raises(RuntimeError, match="binary content"):
        software_factory.commit_change(host, "b", [("ok.py", "x = 1\n"), ("fx.parquet", bad)],
                                       "m", per_file=lambda p: f"BOSS proposal update: {p}")
    assert host.upserts == []                        # nothing of the change landed
    assert software_factory.commit_change(host, "b", [("ok.py", "x = 1\n")], "m") == ["sha"]


def test_no_build_snapshot_is_a_dict_of_read_text():
    """THE CLASS: a snapshot that is restored must be bytes (workspace_perms.snapshot_files).
    A `{p: read_text(...) for p in ...}` in the build is the pattern that corrupted the
    fixtures; a new one fails here."""
    tree = ast.parse(Path(gov.__file__).read_text(encoding="utf-8"))
    found = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.DictComp)
             and any(isinstance(m, ast.Call) and isinstance(m.func, ast.Attribute)
                     and m.func.attr == "read_text" for m in ast.walk(n.value))]
    assert not found, f"text snapshots in governed_code_task_service at lines {found}"
    # ... and every restore is byte-exact: no `_ws_write(root / p, content)` loop over a
    # snapshot's items (a mutation PLANT writes new text on purpose; a restore never does).
    loops = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.For)
             and isinstance(n.iter, ast.Call) and isinstance(n.iter.func, ast.Attribute)
             and n.iter.func.attr == "items" and isinstance(n.iter.func.value, ast.Name)
             and any(w in n.iter.func.value.id for w in ("orig", "snapshot", "before", "saved"))
             and any(isinstance(m, ast.Call) and isinstance(m.func, ast.Name)
                     and m.func.id == "_ws_write" for m in ast.walk(n))]
    assert not loops, f"text restores in governed_code_task_service at lines {loops}"
