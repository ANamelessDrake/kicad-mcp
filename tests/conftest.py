"""Shared test fixtures and skip markers."""

import os
import shutil

import pytest

from kicad_mcp import cli, library

needs_symbol_libs = pytest.mark.skipif(
    not (library.symbol_dir() / "Device.kicad_sym").exists(),
    reason="KiCad symbol libraries not installed",
)
needs_footprint_libs = pytest.mark.skipif(
    not (library.footprint_dir() / "Resistor_SMD.pretty").exists(),
    reason="KiCad footprint libraries not installed",
)
needs_kicad_cli = pytest.mark.skipif(
    shutil.which("kicad-cli") is None, reason="kicad-cli not installed"
)
needs_pcbnew = pytest.mark.skipif(
    cli._find_pcbnew_python() is None, reason="pcbnew Python module not installed"
)


@pytest.fixture(scope="session", autouse=True)
def _isolated_lock_dir(tmp_path_factory):
    """Keep lock files out of the user's cache, for this process and its children."""
    os.environ["KICAD_MCP_LOCK_DIR"] = str(tmp_path_factory.mktemp("locks"))
    yield
    del os.environ["KICAD_MCP_LOCK_DIR"]
