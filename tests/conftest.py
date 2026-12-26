"""Shared test fixtures and skip markers."""

import os
import sys

import pytest

from kicad_mcp import cli, install, library, libtables, render

needs_symbol_libs = pytest.mark.skipif(
    not (library.symbol_dir() / "Device.kicad_sym").exists(),
    reason="KiCad symbol libraries not installed",
)
needs_footprint_libs = pytest.mark.skipif(
    not (library.footprint_dir() / "Resistor_SMD.pretty").exists(),
    reason="KiCad footprint libraries not installed",
)
needs_kicad_cli = pytest.mark.skipif(
    install.find_cli() is None, reason="kicad-cli not installed"
)
needs_pcbnew = pytest.mark.skipif(
    cli._find_pcbnew_python() is None, reason="pcbnew Python module not installed"
)
needs_svg_converter = pytest.mark.skipif(
    render.find_converter() is None, reason="no SVG to PNG converter installed"
)

KICAD_CLI = install.find_cli() or "kicad-cli"
KICAD_MAJOR = int(libtables.kicad_version().split(".")[0])

needs_unix = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows has no Unix permissions, shell scripts or signals"
)


@pytest.fixture
def fake_kicad_cli(tmp_path, monkeypatch):
    """Put a shell script in place of kicad-cli: fake_kicad_cli("exit 3")."""
    if sys.platform == "win32":
        pytest.skip("needs a Unix shell")

    def install(script: str) -> None:
        exe = tmp_path / "fake-kicad-cli"
        exe.write_text(f"#!/bin/sh\n{script}\n")
        exe.chmod(0o755)
        monkeypatch.setattr(cli, "_find_kicad_cli", lambda: str(exe))
    return install


@pytest.fixture(scope="session", autouse=True)
def _isolated_lock_dir(tmp_path_factory):
    """Keep lock files out of the user's cache, for this process and its children."""
    os.environ["KICAD_MCP_LOCK_DIR"] = str(tmp_path_factory.mktemp("locks"))
    yield
    del os.environ["KICAD_MCP_LOCK_DIR"]
