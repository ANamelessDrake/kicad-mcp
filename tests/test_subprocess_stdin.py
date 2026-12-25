"""Child processes must not inherit stdin: it carries the MCP protocol."""

import ast
import os
from pathlib import Path

import kicad_mcp
from kicad_mcp import cli


def test_every_child_process_gets_no_stdin():
    calls = []
    for path in Path(kicad_mcp.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                    and node.func.attr in ("run", "Popen", "call", "check_call", "check_output")):
                stdin = [ast.unparse(k.value) for k in node.keywords if k.arg == "stdin"]
                calls.append((f"{path.name}:{node.lineno}", stdin))
    assert len(calls) >= 5
    assert [where for where, stdin in calls if stdin != ["subprocess.DEVNULL"]] == []


def test_kicad_cli_does_not_eat_protocol_messages(tmp_path, fake_kicad_cli):
    board, out = tmp_path / "b.kicad_pcb", tmp_path / "b.step"
    board.write_text("(kicad_pcb)")
    fake_kicad_cli(f'cat > "{out}"')
    reader, writer = os.pipe()
    saved = os.dup(0)
    try:
        os.write(writer, b"next request")
        os.close(writer)
        os.dup2(reader, 0)
        cli.export_3d(str(board), str(out))
        assert out.read_bytes() == b""
        assert os.read(0, 100) == b"next request"
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(reader)
