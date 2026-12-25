"""Tests for the MCP server: worker threads, unchanged schemas, warnings."""

import json
import os
import shutil
import sys
import time
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP

from kicad_mcp import guard, pcb, server

FIXTURES = Path(__file__).parent / "fixtures"
SRC = Path(guard.__file__).parents[1]


@pytest.fixture
def board(tmp_path):
    return str(shutil.copy(FIXTURES / "simple.kicad_pcb", tmp_path / "b.kicad_pcb"))


def test_schemas_and_docstrings_match_plain_registration():
    registered = anyio.run(server.mcp.list_tools)
    plain = FastMCP("plain")
    for tool in registered:
        plain.tool()(getattr(server, tool.name))
    assert len(registered) >= 50
    assert registered == anyio.run(plain.list_tools)


def test_every_tool_runs_in_a_worker_thread():
    assert [t.name for t in server.mcp._tool_manager.list_tools() if not t.is_async] == []


def _call(tool, **arguments):
    """Call a tool the way the server does, returning its decoded JSON result."""
    content = anyio.run(server.mcp.call_tool, tool, arguments)
    return json.loads(content[0].text)


def test_warning_reaches_the_tool_result(board):
    via = {"file_path": board, "net_name": "GND", "x": 1, "y": 1}
    assert set(_call("pcb_add_via", **via)) == {"uuid"}
    Path(board).with_name("~b.kicad_pcb.lck").write_text('{"hostname":"h","username":"u"}')
    result = _call("pcb_add_via", **via)
    assert set(result) == {"uuid", "warning"}
    assert "open in KiCad" in result["warning"]


def test_warning_is_added_to_a_tools_own_warning(board):
    Path(board).with_name("~b.kicad_pcb.lck").write_text('{"hostname":"h","username":"u"}')
    warning = _call("pcb_autoroute", file_path=board, strategy="simple")["warning"]
    assert "simple router" in warning and "open in KiCad" in warning


def test_quick_call_returns_while_a_slow_one_runs(board):
    """Over real stdio: an edit waiting for a busy board must not stall the server."""
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "kicad_mcp"],
        env={**os.environ, "PYTHONPATH": str(SRC), "KICAD_MCP_LOCK_TIMEOUT": "20"},
    )
    finished = []

    async def run():
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()

            async def slow():
                result = await session.call_tool(
                    "pcb_add_via", {"file_path": board, "net_name": "GND", "x": 1, "y": 1})
                assert not result.isError, result.content
                finished.append("slow")

            async with anyio.create_task_group() as tasks:
                with guard.file_lock(board):
                    tasks.start_soon(slow)
                    await anyio.sleep(0.5)
                    start = time.monotonic()
                    with anyio.fail_after(10):
                        result = await session.call_tool("pcb_read", {"file_path": board})
                    assert not result.isError
                    finished.append("quick")
                    assert time.monotonic() - start < 5

    anyio.run(run)
    assert finished == ["quick", "slow"]
    assert len(pcb.read_pcb(board).vias) == 2
