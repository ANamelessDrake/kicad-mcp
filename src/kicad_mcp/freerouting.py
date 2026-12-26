"""Find, download and run the Freerouting autorouter."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .cli import dies_with_parent

VERSION = "2.6.0"  # the release this module's options were tested with
_RELEASE_URL = f"https://github.com/freerouting/freerouting/releases/download/v{VERSION}/"
# The standalone program per system and processor, with the archive's SHA-256.
# It brings what it needs; the .jar of the same release needs Java 25.
_PROGRAMS = {
    ("linux", "x64"): ("linux-x64.tar.gz",
                       "dafccebde17577c6752e755eaba40504a6b37df03842b57be8b1bc9d17132445"),
    ("linux", "arm64"): ("linux-arm64.tar.gz",
                         "fdbe82a36a1ae1e937819670630cfb5d05e6844850afc0144792e5d6c4ca9ab5"),
    ("darwin", "x64"): ("macos-x64.tar.gz",
                        "f10fc56f6a3683a1de179707713e6604da7422ab0b9d16ba53b10a4d7c763ee5"),
    ("darwin", "arm64"): ("macos-arm64.tar.gz",
                          "3ddca95100520dcb8390e88c6b35ea0609a33e58c4c1892cc78f37f7a645ff5e"),
    ("win32", "x64"): ("windows-x64.zip",
                       "2a93b1521468a2c8f27dadd2ac891b831448968e1ab8d5d3cf390d73b7fec263"),
}
_PROCESSORS = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
_MANUAL = ("Or set the FREEROUTING_JAR environment variable to a freerouting.jar from "
           "https://github.com/freerouting/freerouting/releases, which runs with Java.")
_MAIN_CLASS = "app/freerouting/Freerouting.class"
_CLASS_VERSION_OFFSET = 44  # Java N reads class files up to version N + 44

# After its time is up Freerouting finishes the connection it is working on,
# for up to 30 s, and then writes the result.
_GRACE = 60
_PASS_RE = re.compile(r"Auto-rout(?:er|ing) pass #(\d+) .*completed")


@dataclass
class RoutingRun:
    """What Freerouting did."""

    passes: int
    timed_out: bool
    routed: bool = True  # False if there was nothing to route, so no session was written


# ── A jar of the user's own, with Java ────────────────────────────────────────────────────────


def _find_java() -> tuple[str, int]:
    """Path and major version of the installed Java."""
    java = shutil.which("java")
    if not java:
        raise RuntimeError(
            "Java not found, which a freerouting.jar needs. Install it, or leave out "
            "freerouting_jar and FREEROUTING_JAR to use the standalone Freerouting."
        )
    try:
        result = subprocess.run([java, "-version"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"{java} does not run: {e}") from e
    match = re.search(r'version "(?:1\.)?(\d+)', result.stderr + result.stdout)
    if result.returncode != 0 or not match:
        raise RuntimeError(f"{java} does not run: {(result.stderr or result.stdout).strip()}")
    return java, int(match.group(1))


def _required_java(jar: Path) -> int:
    """The oldest Java that can run a Freerouting jar."""
    try:
        with zipfile.ZipFile(jar) as archive, archive.open(_MAIN_CLASS) as main:
            header = main.read(8)
    except (OSError, zipfile.BadZipFile, KeyError) as e:
        raise RuntimeError(f"{jar} is not a complete Freerouting jar ({e}).") from e
    return int.from_bytes(header[6:8], "big") - _CLASS_VERSION_OFFSET


def _check_java(jar: Path, java_version: int) -> int:
    """Raise unless this Java runs the jar. Returns the version the jar needs."""
    needed = _required_java(jar)
    if java_version < needed:
        raise RuntimeError(
            f"{jar} needs Java {needed}, but Java {java_version} is installed. Install a newer "
            "Java, or leave out freerouting_jar and FREEROUTING_JAR to use the standalone "
            "Freerouting, which needs none."
        )
    return needed


# ── The standalone program ──────────────────────────────────────────────────


def _cache_dir() -> Path:
    return Path.home() / ".cache" / "kicad-mcp"


def _program_path() -> Path:
    name = f"freerouting-cli-{VERSION}" + (".exe" if sys.platform == "win32" else "")
    return _cache_dir() / name


def get_program() -> Path:
    """Path of the standalone Freerouting, downloaded and verified if it isn't there yet."""
    program = _program_path()
    if program.is_file():  # only put there complete
        return program
    system = (sys.platform, _PROCESSORS.get(platform.machine().lower(), platform.machine()))
    if system == ("win32", "arm64"):
        system = ("win32", "x64")  # Windows translates it
    if system not in _PROGRAMS:
        raise RuntimeError(f"There is no standalone Freerouting for {' '.join(system)}. {_MANUAL}")
    asset, sha256 = _PROGRAMS[system]
    archive = _download(f"{_RELEASE_URL}freerouting-cli-{VERSION}-{asset}", sha256)
    _install(archive, asset, program)
    return program


def _install(archive: bytes, asset: str, program: Path) -> None:
    """Unpack the one file in the archive; program only appears once it is complete."""
    if asset.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            content = z.read("freerouting-cli.exe")
    else:
        with tarfile.open(fileobj=io.BytesIO(archive)) as t:
            content = t.extractfile("freerouting-cli").read()
    partial = None
    try:
        program.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{program.name}.", suffix=".part", dir=program.parent)
        partial = Path(name)
        with os.fdopen(fd, "wb") as out:
            out.write(content)
        partial.chmod(0o755)
        try:
            os.replace(partial, program)
        except PermissionError:  # Windows: another server was faster and already runs it
            if not program.is_file():
                raise
    except OSError as e:
        raise RuntimeError(f"Failed to save Freerouting: {e}.") from e
    finally:
        if partial is not None:
            with contextlib.suppress(FileNotFoundError):
                partial.unlink()


def _download(url: str, sha256: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "kicad-mcp"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            content = response.read()
    except (OSError, http.client.HTTPException) as e:
        raise RuntimeError(f"Failed to download Freerouting: {e}. {_MANUAL}") from e
    if hashlib.sha256(content).hexdigest() != sha256:
        raise RuntimeError(f"The Freerouting download from {url} is incomplete or altered "
                           f"(its checksum is wrong) and was discarded. {_MANUAL}")
    return content


def _command(jar: str | None) -> tuple[list[str], bool]:
    """How to start Freerouting, and whether it is a release up to 2.1."""
    jar = jar or os.environ.get("FREEROUTING_JAR")
    if not jar:
        return [str(get_program())], False
    if not Path(jar).is_file():
        raise RuntimeError(f"The Freerouting jar is set to {jar}, which does not exist.")
    java, java_version = _find_java()
    return [java, "-jar", jar], _check_java(Path(jar), java_version) <= 21


# ── Running it ──────────────────────────────────────────────────────────────


def run_freerouting(
    dsn_path: str,
    output_ses_path: str,
    freerouting_jar: str | None = None,
    timeout: int = 300,
    max_passes: int = 20,
    ignore_net_classes: list[str] | None = None,
) -> str:
    """Run the Freerouting autorouter on a DSN file. Returns the session file's path.

    See route(), which also reports what was done. Raises RuntimeError if there
    was nothing to route.
    """
    run = route(dsn_path, output_ses_path, freerouting_jar, timeout, max_passes,
                ignore_net_classes)
    if not run.routed:
        raise RuntimeError("Freerouting found nothing to route, so it wrote no session file.")
    return output_ses_path


def route(
    dsn_path: str,
    output_ses_path: str,
    freerouting_jar: str | None = None,
    timeout: int = 300,
    max_passes: int = 20,
    ignore_net_classes: list[str] | None = None,
) -> RoutingRun:
    """Route a DSN file into a Specctra session file.

    When timeout seconds are over Freerouting is asked to stop and still
    writes what it has routed. If it does not stop within another minute it
    is killed and RuntimeError is raised.

    ignore_net_classes: net classes to leave unrouted, e.g. a GND class that
    copper pours and stitching vias will connect. Their nets are changed in
    the DSN file.
    """
    if not Path(dsn_path).is_file():  # Freerouting would wait for it until the time is up
        raise FileNotFoundError(f"DSN file not found: {dsn_path}")
    program, old = _command(freerouting_jar)
    session = Path(output_ses_path)
    session.unlink(missing_ok=True)
    if ignore_net_classes:
        # The option for this is not reliable: without a window 2.1 ignores it
        design = Path(dsn_path)
        design.write_text(
            without_net_classes(design.read_text(encoding="utf-8"), ignore_net_classes),
            encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="freerouting_") as settings:
        # Windows can't replace a process: it would go on alone, out of reach
        wrapper = [] if sys.platform == "win32" else [
            sys.executable, "-c", dies_with_parent() + "os.execvp(sys.argv[1], sys.argv[1:])"]
        cmd = [
            *wrapper, *program,
            "-de", dsn_path,
            "-do", output_ses_path,
            "-mp", str(max_passes),
            "-da",  # no usage statistics
            "--gui.enabled=false",
            "-mt", "1",  # more threads for its optimizer give a different result each time
            f"--router.job_timeout={_hms(timeout)}",
            # Its settings file is shared by all runs and would keep options
            f"--user_data_path={settings}",
        ]
        if old:
            # Without a window 2.1 ignores its option for max_passes and goes
            # on for up to 999 passes; only this internal setting stops it
            cmd.append(f"--router.stop_pass_no={max_passes}")
        env = {**os.environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
        started = time.monotonic()
        try:
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    errors="replace", timeout=timeout + _GRACE, env=env)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(
                f"it did not finish within {timeout} s, nor stop in the {_GRACE} s after that, "
                "and was killed. Try a longer timeout, or fewer nets at once with "
                "ignore_net_classes."
            ) from e

    elapsed = time.monotonic() - started
    output = f"{result.stderr}\n{result.stdout}"
    if result.returncode != 0:
        raise RuntimeError(f"it exited with code {result.returncode}: {_last_lines(output)}")
    passes = max((int(n) for n in _PASS_RE.findall(output)), default=0)
    if not session.is_file() or not session.stat().st_size:
        if passes == 1 and " ERROR " not in output:
            return RoutingRun(passes=0, timed_out=False, routed=False)
        raise RuntimeError(f"it wrote no result: {_last_lines(output)}")
    return RoutingRun(passes=passes, timed_out=elapsed >= timeout)


_DSN_NAME = r'(?:"[^"]*"|[^()\s"]+)'
_DSN_CLASS_RE = re.compile(rf"\(class ({_DSN_NAME})((?:\s+{_DSN_NAME})*)")
_DSN_NET_RE = re.compile(rf"(\(net ({_DSN_NAME}))\s*\(pins(?:\s+{_DSN_NAME})*\s*\)")


def without_net_classes(dsn: str, classes: list[str]) -> str:
    """Take the pins of these net classes' nets out of a DSN, so that nobody routes them.

    The pins stay obstacles, and so do existing tracks and vias of the nets.
    """
    # KiCad's DSN export renames the Default class
    wanted = {"kicad_default" if name == "Default" else name for name in classes}
    nets = {
        net for name, members in _DSN_CLASS_RE.findall(dsn) if name.strip('"') in wanted
        for net in re.findall(_DSN_NAME, members)
    }
    return _DSN_NET_RE.sub(lambda m: m[1] if m[2] in nets else m[0], dsn)


def _hms(seconds: int) -> str:
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def _last_lines(output: str) -> str:
    """The errors Freerouting logged, or else its last log lines, without its statistics."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    logged = [line for line in lines if re.search(r"\b(ERROR|WARN|INFO)\b|Exception", line)]
    errors = [line for line in logged if " INFO " not in line]
    return "\n".join((errors or logged or lines)[-8:]) or "no output"
