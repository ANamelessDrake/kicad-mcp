"""Where KiCad is installed: its programs, its Python and its library folders.

On Linux they are on the PATH and in /usr. The Windows and macOS installers
put everything in one folder and leave the PATH alone.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path


def _windows_installs() -> list[Path]:
    """KiCad's version folders, e.g. C:\\Program Files\\KiCad\\9.0, newest first."""
    found = []
    for variable, below in (("ProgramFiles", "KiCad"), ("LOCALAPPDATA", "Programs/KiCad")):
        base = Path(os.environ[variable]) / below if os.environ.get(variable) else None
        if base and base.is_dir():
            found += [d for d in base.iterdir() if re.fullmatch(r"\d+\.\d+", d.name)]
    return sorted(found, key=lambda d: tuple(map(int, d.name.split("."))), reverse=True)


def _mac_installs() -> list[Path]:
    apps = [base / "KiCad" / "KiCad.app" / "Contents"
            for base in (Path("/Applications"), Path.home() / "Applications")]
    return [app for app in apps if app.is_dir()]


def find_cli() -> str | None:
    """The kicad-cli program: the one on the PATH, or else the newest installed."""
    on_path = shutil.which("kicad-cli")
    if on_path:
        return on_path
    if sys.platform == "win32":
        candidates = [d / "bin" / "kicad-cli.exe" for d in _windows_installs()]
    elif sys.platform == "darwin":
        candidates = [d / "MacOS" / "kicad-cli" for d in _mac_installs()]
    else:
        candidates = []
    return next((str(c) for c in candidates if c.is_file()), None)


def _root() -> Path | None:
    """The folder that the kicad-cli in use was installed into, on Windows and macOS."""
    cli = find_cli()
    if cli is None or sys.platform not in ("win32", "darwin"):
        return None
    return Path(cli).resolve().parent.parent


def pythons() -> list[str]:
    """Python interpreters that may have pcbnew, the likeliest first.

    The Python of KiCad itself goes first: it fits the kicad-cli in use.
    """
    root = _root()
    bundled = []
    if root and sys.platform == "win32":
        bundled = [root / "bin" / "python.exe"]
    elif root:
        bundled = [root / "Frameworks" / "Python.framework" / "Versions" / "Current" / "bin" / "python3"]
    named = [shutil.which(name) for name in ("python3.13", "python3.12", "python3")]
    return [str(p) for p in bundled if p.is_file()] + [sys.executable] + [p for p in named if p]


def library_dirs(kind: str) -> tuple[str, ...]:
    """Where KiCad's own "symbols", "footprints" or "3dmodels" may be."""
    root = _root()
    if root:
        share = root / "share" / "kicad" if sys.platform == "win32" else root / "SharedSupport"
        return (str(share / kind),)
    return f"/usr/share/kicad/{kind}", f"/usr/local/share/kicad/{kind}"
