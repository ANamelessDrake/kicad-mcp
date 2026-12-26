"""Finding KiCad where the Windows and macOS installers put it."""

import sys
from pathlib import Path

import pytest

from kicad_mcp import install


def _file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return path


@pytest.fixture
def nothing_on_path(monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda name: None)


@pytest.fixture
def windows(tmp_path, monkeypatch, nothing_on_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    return tmp_path


def test_newest_version_on_windows(windows):
    for version in ("8.0", "10.0", "9.0"):
        for name in ("kicad-cli.exe", "python.exe"):
            _file(windows / "Program Files" / "KiCad" / version / "bin" / name)
    (windows / "Program Files" / "KiCad" / "11.0" / "bin").mkdir(parents=True)  # uninstalled
    root = windows / "Program Files" / "KiCad" / "10.0"
    assert install.find_cli() == str(root / "bin" / "kicad-cli.exe")
    assert install.pythons()[0] == str((root / "bin" / "python.exe").resolve())
    assert install.library_dirs("symbols") == (str((root / "share/kicad/symbols").resolve()),)


def test_installed_for_one_user_on_windows(windows):
    exe = _file(windows / "Local" / "Programs" / "KiCad" / "9.0" / "bin" / "kicad-cli.exe")
    assert install.find_cli() == str(exe)


def test_path_comes_first(windows, monkeypatch):
    _file(windows / "Program Files" / "KiCad" / "10.0" / "bin" / "kicad-cli.exe")
    chosen = _file(windows / "KiCad 8" / "bin" / "kicad-cli.exe")
    monkeypatch.setattr(install.shutil, "which",
                        lambda name: str(chosen) if name == "kicad-cli" else None)
    assert install.find_cli() == str(chosen)
    assert install.library_dirs("footprints") == (
        str((windows / "KiCad 8/share/kicad/footprints").resolve()),)


def test_mac_application(tmp_path, monkeypatch, nothing_on_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    app = tmp_path / "KiCad.app" / "Contents"
    monkeypatch.setattr(install, "_mac_installs", lambda: [app])
    exe = _file(app / "MacOS" / "kicad-cli")
    python = _file(app / "Frameworks/Python.framework/Versions/Current/bin/python3")
    assert install.find_cli() == str(exe)
    assert install.pythons() == [str(python.resolve()), sys.executable]
    assert install.library_dirs("symbols") == (str((app / "SharedSupport/symbols").resolve()),)


def test_not_installed(windows):
    assert install.find_cli() is None
    assert install.pythons() == [sys.executable]
