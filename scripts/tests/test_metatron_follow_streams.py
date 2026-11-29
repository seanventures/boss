"""/follow over the event stream (BOSSAPP-1510): a step change prints when it happens, not on
the next 3 s read; a step's own output prints as it is written (redacted); without a stream
the follow falls back to reading on its timer."""

from __future__ import annotations

import asyncio
import io
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("rich")
pytest.importorskip("prompt_toolkit")

from prompt_toolkit.output import DummyOutput  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_metatron_tui import SECRET, _config, tui  # noqa: E402

render = tui.sibling("metatron_render")
shell_module = tui.sibling("metatron_shell")


def test_parse_sse_reads_messages_names_and_ids_and_skips_pings():
    body = (b"retry: 3000\n: connected\n\nevent: ready\ndata: {}\n\n: ping\n\n"
            b"id: c1:|t~x|4\ndata: {\"source\":\"output\",\"id\":\"4\"}\n\n")
    got = list(tui.parse_sse(io.BytesIO(body)))
    assert [m["event"] for m in got] == ["ready", "message"]
    assert got[1]["id"] == "c1:|t~x|4" and got[1]["data"]["source"] == "output"


class StreamingClient:
    """The run moves once; the stream says so (and carries a chunk) long before a 60 s timer."""

    def __init__(self, *, stream: bool):
        self.config = _config()
        self.project_id = "boss-dogfood"
        self.stream = stream
        self.reads = 0
        self.moved = threading.Event()
        self.asked: list[dict[str, Any]] = []

    def run(self, run_id: str) -> dict[str, Any]:
        self.reads += 1
        done = self.moved.is_set()
        return {"id": run_id, "status": "succeeded" if done else "running",
                "steps": [{"step_id": "build", "status": "succeeded" if done else "running"}]}

    def events(self, **kw: Any):
        self.asked.append(kw)
        if not self.stream:
            raise tui.StreamUnavailable("HTTP 404")
        yield {"event": "ready", "id": "", "data": {}}
        yield {"event": "message", "id": "c1:||1", "data": {
            "source": "output", "id": "1", "data": {"run_id": "wfr_1", "step_id": "build",
                                                    "stream": "stdout", "chunk": f"pushing {SECRET}"}}}
        self.moved.set()
        yield {"event": "message", "id": "c1:||1", "data": {
            "source": "step", "id": "step:x", "entity_id": "wfr_1",
            "data": {"run_id": "wfr_1", "step_id": "build", "status": "succeeded"}}}
        time.sleep(5)


def _follow(client, follow_every: float) -> tuple[str, float]:
    buffer = io.StringIO()
    shell = shell_module.Shell(tui, client, console=render.make_console(buffer, width=100),
                               output=DummyOutput(), follow_every=follow_every)
    started = time.monotonic()
    asyncio.run(shell._follow("wfr_1", client.run("wfr_1")))
    return buffer.getvalue(), time.monotonic() - started


def test_follow_prints_a_step_change_and_its_output_as_the_stream_says_them():
    client = StreamingClient(stream=True)
    out, took = _follow(client, follow_every=60)
    assert took < 5, f"/follow waited {took:.1f}s for a change the stream had said"
    assert "build › pushing" in out and SECRET not in out
    assert client.asked[0]["sources"] == "event,step,output" and client.asked[0]["run_id"] == "wfr_1"


def test_follow_without_a_stream_reads_on_its_timer():
    client = StreamingClient(stream=False)
    threading.Timer(0.3, client.moved.set).start()
    out, took = _follow(client, follow_every=0.2)
    assert client.reads >= 2 and took < 5
