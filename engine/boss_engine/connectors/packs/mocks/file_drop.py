"""Mock: a file/SFTP alert drop (G12). A monitoring system that leaves alert files in a watched
drop directory. The mock writes seeded alert files itself (`seed_drop`), lists what has appeared
since a cursor (`poll_drops`), and reads one back (`read_drop`) — in-process, no SFTP daemon.

Determinism: the alert contents come from :class:`SyntheticDataset`, and file names carry a
sequence number, so the same seed drops the same files in the same order.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional

from ..contract import (
    ConfigField,
    ConnectorSpec,
    Health,
    OperationFailed,
    OperationSpec,
    PackConnectorBase,
)
from ..registry import REGISTRY
from ..synthetic import SyntheticDataset

_SAFE_NAME_ERR = "drop names stay inside the drop directory (no separators, no '..')"


@REGISTRY.register
class FileDropMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_file_drop",
        label="File drop (mock)",
        description="A watched drop directory where alert files appear, as an SFTP drop would "
                    "leave them. Seeded: the same seed drops the same files.",
        kind="mock",
        capabilities=("ingest", "poll", "read"),
        operations=(
            OperationSpec("seed_drop", "ingest",
                          "Write the next `count` seeded alert files into the drop directory.",
                          params=("count",)),
            OperationSpec("poll_drops", "poll",
                          "Names of files that appeared after `cursor`; answers the new cursor.",
                          optional=("cursor",)),
            OperationSpec("list_drops", "read", "Every file currently in the drop directory."),
            OperationSpec("read_drop", "read", "Parse one dropped alert file.",
                          params=("name",)),
        ),
        config_fields=(
            ConfigField("drop_dir", "The watched drop directory (a test's tmp_path).",
                        required=True),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self.dataset = SyntheticDataset(seed)
        self._dropped = 0

    @property
    def drop_dir(self) -> Path:
        return Path(self.config["drop_dir"])

    def op_seed_drop(self, count: int) -> list[str]:
        self.drop_dir.mkdir(parents=True, exist_ok=True)
        names = []
        for _ in range(int(count)):
            alert = self.dataset.alerts[self._dropped % len(self.dataset.alerts)]
            name = f"alert-{self._dropped:05d}-{alert['id']}.json"
            path = self.drop_dir / name
            path.write_text(json.dumps(alert, sort_keys=True, indent=2), encoding="utf-8")
            names.append(name)
            self._dropped += 1
        return names

    def op_list_drops(self) -> list[str]:
        if not self.drop_dir.is_dir():
            return []
        return sorted(p.name for p in self.drop_dir.iterdir() if p.is_file())

    def op_poll_drops(self, cursor: str = "") -> dict[str, Any]:
        names = [n for n in self.op_list_drops() if n > (cursor or "")]
        return {"files": names, "cursor": names[-1] if names else (cursor or "")}

    def op_read_drop(self, name: str) -> dict[str, Any]:
        clean = str(name)
        if "/" in clean or "\\" in clean or ".." in clean:
            raise OperationFailed(_SAFE_NAME_ERR, code="bad_request", connector=self.spec.key)
        path = self.drop_dir / clean
        if not path.is_file():
            raise OperationFailed(f"no dropped file named {clean}", code="not_found",
                                  connector=self.spec.key)
        return json.loads(path.read_text(encoding="utf-8"))

    def health(self) -> Health:
        exists = self.drop_dir.is_dir()
        return Health(ok=exists or not self._dropped,
                      detail="drop directory ready" if exists else "drop directory not created yet",
                      checks={"drop_dir_exists": exists})


__all__ = ["FileDropMock"]
