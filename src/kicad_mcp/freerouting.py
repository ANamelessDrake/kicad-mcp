"""Find, download and run the Freerouting autorouter."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .cli import dies_with_parent

# The release this module's options were tested with. Later ones (2.2 and up)
# need Java 25, which few systems have, so the latest release is not used.
VERSION = "2.1.0"
_JAR_URL = (f"https://github.com/freerouting/freerouting/releases/download/v{VERSION}/"
            f"freerouting-{VERSION}.jar")
_JAR_SHA256 = "2c07d58f75dac03782664081e7a58b41c25400d871a9fcf166a2ea6fe60d5def"
_MAIN_CLASS = "app/freerouting/Freerouting.class"
_CLASS_VERSION_OFFSET = 44  # Java N reads class files up to version N + 44

# After its time is up Freerouting finishes the connection it is working on,
# for up to 30 s, and then writes the result. Starting Java takes a few more.
_GRACE = 60
_PASS_RE = re.compile(r"Auto-router pass #(\d+) .*completed")


@dataclass
class RoutingRun:
    """What Freerouting did."""

    passes: int
    timed_out: bool
    routed: bool = True  # False if there was nothing to route, so no session was written


# ── Java and the jar ────────────────────────────────────────────────────────


def _find_java() -> tuple[str, int]:
    """Path and major version of the installed Java."""
    java = shutil.which("java")
    if not java:
        raise RuntimeError(
            "Java not found. Freerouting requires a Java runtime, version 21 or later. "
            "Install Java (e.g., 'sudo dnf install java-latest-openjdk' or "
            "'sudo apt install default-jre')."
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
            f"Java, or use Freerouting {VERSION}, which runs on Java 21, through "
            "freerouting_jar or the FREEROUTING_JAR environment variable."
        )
    return needed


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() if sys.version_info >= (3, 11) \
            else hashlib.sha256(f.read()).hexdigest()


def _cache_dir() -> Path:
    return Path.home() / ".cache" / "kicad-mcp"


def _get_freerouting_jar() -> str:
    """Path of the Freerouting jar: FREEROUTING_JAR, the cached one, or a new download."""
    override = os.environ.get("FREEROUTING_JAR")
    if override:
        if not Path(override).is_file():
            raise RuntimeError(f"FREEROUTING_JAR is set to {override}, which does not exist.")
        return override
    cached = _cache_dir() / f"freerouting-{VERSION}.jar"
    # Earlier versions of this module saved whatever was the latest release as
    # freerouting.jar, without checking it
    for jar in (cached, _cache_dir() / "freerouting.jar"):
        if jar.is_file() and _sha256(jar) == _JAR_SHA256:
            return str(jar)
    _download(_JAR_URL, _JAR_SHA256, cached)
    return str(cached)


def _download(url: str, sha256: str, target: Path) -> None:
    """Download a file; target only appears once it is complete and verified."""
    manual = (f"Download {_JAR_URL} manually and set the FREEROUTING_JAR environment "
              "variable to its path.")
    partial = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=target.parent)
        partial = Path(name)
        digest = hashlib.sha256()
        request = urllib.request.Request(url, headers={"User-Agent": "kicad-mcp"})
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(request, timeout=60) as response:
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != sha256:
            raise RuntimeError(f"The Freerouting download from {url} is incomplete or altered "
                               f"(its checksum is wrong) and was discarded. {manual}")
        os.replace(partial, target)
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"Failed to download Freerouting: {e}. {manual}") from e
    finally:
        if partial is not None:
            with contextlib.suppress(FileNotFoundError):
                partial.unlink()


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
    java, java_version = _find_java()
    jar = Path(freerouting_jar or _get_freerouting_jar())
    needed = _check_java(jar, java_version)

    if not Path(dsn_path).is_file():  # Freerouting would wait for it until the time is up
        raise FileNotFoundError(f"DSN file not found: {dsn_path}")
    session = Path(output_ses_path)
    session.unlink(missing_ok=True)
    if ignore_net_classes:
        # Without a window 2.1 ignores its own option for this
        design = Path(dsn_path)
        design.write_text(
            without_net_classes(design.read_text(encoding="utf-8"), ignore_net_classes),
            encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="freerouting_") as settings:
        cmd = [
            sys.executable, "-c", dies_with_parent() + "os.execvp(sys.argv[1], sys.argv[1:])",
            java, "-jar", str(jar),
            "-de", dsn_path,
            "-do", output_ses_path,
            "-mp", str(max_passes),
            "-da",  # no usage statistics
            "--gui.enabled=false",
            f"--router.max_passes={max_passes}",
            f"--router.job_timeout={_hms(timeout)}",
            # Its settings file is shared by all runs and would keep options
            f"--user_data_path={settings}",
        ]
        if needed <= 21:
            # Without a window 2.1 ignores both ways to set max_passes and goes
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
