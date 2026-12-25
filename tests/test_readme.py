"""The README lists the tools the server has."""

import asyncio
import re
from pathlib import Path

from kicad_mcp.server import mcp

README = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")


def test_lists_every_tool_once():
    listed = re.findall(r"^\| `(\w+)` \| ", README.partition("## Tools")[2], flags=re.M)
    assert sorted(listed) == sorted(tool.name for tool in asyncio.run(mcp.list_tools()))


def test_counts():
    tools = README.partition("\n## Tools (")[2].partition("\n## ")[0]
    total, *sections = re.split(r"^### ", tools, flags=re.M)
    counted = [s for s in sections if re.match(r".*\(\d+\)\n", s)]
    counts = [int(re.search(r"\((\d+)\)", s)[1]) for s in counted]
    assert counts == [len(re.findall(r"^\| `", s, flags=re.M)) for s in counted]
    assert int(total.split(")")[0]) == sum(counts)
