"""Safe access to design files: type checks, locking, atomic writes, KiCad detection.

Several MCP server processes, and several worker threads inside each, can edit
one design at the same time. Every edit is a read-modify-write of the whole
file, so two that overlap would silently drop one of the changes. The edits()
decorator takes a cross-process lock for the whole operation and rejects paths
of the wrong type, or that don't exist, before anything is touched.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import inspect
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

logger = logging.getLogger("kicad_mcp")

_F = TypeVar("_F", bound=Callable[..., Any])
_T = TypeVar("_T")

DEFAULT_LOCK_TIMEOUT = 30.0


# ── File types ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FileKind:
    """A KiCad design file type: its extension and top-level S-expression tag."""

    label: str
    suffix: str
    root_tag: str
    hint: str


SCHEMATIC = FileKind(
    "schematic", ".kicad_sch", "kicad_sch",
    "Start a new schematic with schematic_place_symbol or schematic_add_lib_symbol.",
)
BOARD = FileKind(
    "board", ".kicad_pcb", "kicad_pcb",
    "Start a new board with pcb_set_board_outline, pcb_place_footprint, "
    "pcb_place_footprint_array or sync_schematic_to_pcb.",
)
_KINDS = (SCHEMATIC, BOARD)


def check_path(file_path: str | Path, kind: FileKind, create: bool = False) -> None:
    """Raise unless file_path names an existing file of this kind.

    With create, the file itself may be missing but its directory may not.
    """
    path = Path(file_path)
    if path.suffix.lower() != kind.suffix:
        raise ValueError(f"Not a {kind.label} file: {path} (expected a {kind.suffix} path).")
    if path.is_dir():
        raise IsADirectoryError(f"{path} is a directory, not a {kind.label} file.")
    if path.exists():
        return
    if not create:
        raise FileNotFoundError(f"{kind.label.capitalize()} file not found: {path}. {kind.hint}")
    parent = Path(os.path.realpath(path)).parent
    if not parent.is_dir():
        raise FileNotFoundError(f"Directory does not exist: {parent}. Create it first.")


def check_content(file_path: str | Path, root_tag: str | None) -> None:
    """Raise if a file's extension and its top-level tag belong to different types."""
    suffix = Path(file_path).suffix.lower()
    for kind in _KINDS:
        if (suffix == kind.suffix) != (root_tag == kind.root_tag):
            raise ValueError(
                f"{file_path}: extension {suffix or '(none)'} doesn't match its content, "
                f"a ({root_tag} ...) file."
            )


# ── Atomic writes ───────────────────────────────────────────────────────────


def _read_umask() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return umask


# The umask can only be read by changing it, which would race between worker
# threads, so it is read once at import.
_UMASK = _read_umask()


def atomic_write_text(file_path: str | Path, text: str) -> None:
    """Replace a file's text in one step, keeping its permissions.

    An interrupted write never leaves a truncated file, and a reader sees the
    old or the new content, never a mix. A symlink is followed, not replaced.
    """
    atomic_write_texts([(file_path, text)])


def atomic_write_texts(files: Iterable[tuple[str | Path, str]]) -> None:
    """Replace the text of several files, in the order given: all of them or none.

    Everything that can take time or run out of space happens first, next to
    the files, so only renames are left. If one fails, the files already
    replaced get their old content back and new ones are removed. Each file
    is replaced as by atomic_write_text. Only a process killed between two of
    the renames can leave some files new and others old.
    """
    files = [(path, os.path.realpath(path), text) for path, text in files]
    if len({target for _, target, _ in files}) < len(files):
        raise ValueError("The same file is named twice.")
    staged: list[tuple[str, str]] = []  # target, its new content
    backups: dict[str, str | None] = {}  # target -> its old content; None for a new file
    replaced: list[str] = []
    try:
        for _, target, text in files:
            staged.append((target, _new_file_beside(target, text)))
        for target, _ in staged[:-1]:  # nothing can fail after the last one
            backups[target] = _copy_beside(target) if os.path.exists(target) else None
        for target, new in staged:
            when_free(lambda: os.replace(new, target))
            replaced.append(target)
    except BaseException as e:
        if len(replaced) < len(files):
            _put_back(replaced, backups, e)
        raise
    finally:
        for leftover in [new for _, new in staged] + [b for b in backups.values() if b]:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(leftover)
    for path, _, _ in files:
        note_if_open_in_kicad(path)


def when_free(action: Callable[[], _T]) -> _T:
    """Do something with a file, on Windows again for up to 2 s while access is denied.

    Windows refuses to replace or open a file at the moments another process
    has it open, be it a virus scanner or a server that only looks up its path.
    """
    deadline = time.monotonic() + 2
    while True:
        try:
            return action()
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() > deadline:
                raise
        time.sleep(random.uniform(0.005, 0.05))


def _put_back(replaced: list[str], backups: dict[str, str | None], cause: BaseException) -> None:
    """Undo replacements. Raises if one can't be undone, naming where its old content is."""
    stuck = []
    for target in reversed(replaced):
        backup = backups[target]
        try:
            if backup is None:
                when_free(lambda: os.unlink(target))
            else:
                when_free(lambda: os.replace(backup, target))
        except OSError as e:
            if backup is not None:
                backups[target] = None  # keep it: it is the only copy
            stuck.append(f"{target} ({e.strerror}; old content: {backup or 'none, it is new'})")
    if stuck:
        raise RuntimeError(
            f"Saving failed ({cause}), and these files could not be put back: {'; '.join(stuck)}."
        ) from cause


def _temporary_beside(target: str) -> tuple[int, str]:
    return tempfile.mkstemp(prefix=".kicad_mcp_", suffix=".tmp", dir=os.path.dirname(target))


def _new_file_beside(target: str, text: str) -> str:
    """Write text to a temporary file next to target, with the permissions target should have."""
    fd, path = _temporary_beside(target)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        if os.path.exists(target):
            os.chmod(path, os.stat(target).st_mode & 0o7777)
        else:
            os.chmod(path, 0o666 & ~_UMASK)
    except BaseException:
        os.unlink(path)
        raise
    return path


def _copy_beside(target: str) -> str:
    fd, path = _temporary_beside(target)
    os.close(fd)
    try:
        shutil.copy2(target, path)
    except BaseException:
        os.unlink(path)
        raise
    return path


# ── Locking ─────────────────────────────────────────────────────────────────


class FileBusyError(TimeoutError):
    """Another operation held a design file's lock for longer than the wait limit."""


def lock_dir() -> Path:
    """Folder for lock files: KICAD_MCP_LOCK_DIR, or ~/.cache/kicad-mcp/locks.

    Every process editing the same designs must use the same folder.
    """
    override = os.environ.get("KICAD_MCP_LOCK_DIR")
    return Path(override) if override else Path.home() / ".cache" / "kicad-mcp" / "locks"


def _default_timeout() -> float:
    value = os.environ.get("KICAD_MCP_LOCK_TIMEOUT")
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            logger.warning("Ignoring invalid KICAD_MCP_LOCK_TIMEOUT=%r", value)
    return DEFAULT_LOCK_TIMEOUT


def _try_os_lock(fd: int) -> bool:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            # Lock a byte far past the end, so the holder's details stay readable
            os.lseek(fd, 1 << 30, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


class _PathLock:
    """Lock for one real path: an RLock between threads, an OS lock between processes.

    The OS drops its lock when the holding process dies, so a crash never
    leaves a design locked.
    """

    def __init__(self, real_path: str) -> None:
        self.real_path = real_path
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._fd = -1
        self._lock_path = Path()

    def acquire(self, deadline: float, operation: str) -> None:
        if not self._thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise self._busy()
        try:
            if self._depth == 0:
                self._acquire_os_lock(deadline, operation)
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            if fcntl is not None:
                # Removed while still held; waiters notice and reopen (see below)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self._lock_path)
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            else:
                os.lseek(self._fd, 1 << 30, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
            os.close(self._fd)
        self._thread_lock.release()

    def _acquire_os_lock(self, deadline: float, operation: str) -> None:
        folder = lock_dir()
        self._lock_path = folder / (hashlib.sha256(self.real_path.encode()).hexdigest() + ".lock")
        while True:
            try:
                folder.mkdir(parents=True, exist_ok=True)
                fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as e:
                raise OSError(
                    f"Can't create a lock file in {folder} ({e.strerror}). Set "
                    "KICAD_MCP_LOCK_DIR to a writable folder shared by all KiCad MCP servers."
                ) from e
            if _try_os_lock(fd):
                if self._is_current(fd):
                    self._fd = fd
                    self._describe_holder(operation)
                    return
                os.close(fd)  # the previous holder removed this file; lock the new one
                continue
            os.close(fd)
            if time.monotonic() >= deadline:
                raise self._busy()
            time.sleep(random.uniform(0.005, 0.03))

    def _is_current(self, fd: int) -> bool:
        try:
            return os.path.samestat(os.fstat(fd), os.stat(self._lock_path))
        except FileNotFoundError:
            return False

    def _describe_holder(self, operation: str) -> None:
        info = {"pid": os.getpid(), "operation": operation, "since": time.time(),
                "file": self.real_path}
        os.ftruncate(self._fd, 0)
        os.lseek(self._fd, 0, os.SEEK_SET)
        os.write(self._fd, json.dumps(info).encode())

    def _busy(self) -> FileBusyError:
        holder = ""
        try:
            info = json.loads(self._lock_path.read_text(encoding="utf-8"))
            age = max(0, round(time.time() - info["since"]))
            holder = f" by {info['operation']} (process {info['pid']}, running for {age} s)"
        except (OSError, ValueError, KeyError, TypeError):
            pass  # released meanwhile
        return FileBusyError(
            f"{self.real_path} is being edited{holder}. Nothing was changed; try again when "
            "that finishes. KICAD_MCP_LOCK_TIMEOUT sets how many seconds to wait."
        )


_locks: dict[str, _PathLock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: str | Path) -> _PathLock:
    key = os.path.normcase(os.path.realpath(path))
    with _locks_guard:
        return _locks.setdefault(key, _PathLock(key))


@contextlib.contextmanager
def file_lock(
    *paths: str | Path, timeout: float | None = None, operation: str = "another operation"
) -> Iterator[None]:
    """Hold an exclusive lock on every given path, across threads and processes.

    Reentrant within a thread. Paths are locked in a fixed order, so
    operations needing several files should name them all in one call: that
    is what keeps two of them from deadlocking. Raises FileBusyError after
    timeout seconds in total (default KICAD_MCP_LOCK_TIMEOUT, or 30).
    """
    deadline = time.monotonic() + (_default_timeout() if timeout is None else timeout)
    locks = sorted({id(lk): lk for lk in map(_lock_for, paths)}.values(),
                   key=lambda lk: lk.real_path)
    held: list[_PathLock] = []
    try:
        for lock in locks:
            lock.acquire(deadline, operation)
            held.append(lock)
        yield
    finally:
        for lock in reversed(held):
            lock.release()


def edits(
    kind: FileKind, *, create: bool = False, via_pcbnew: bool = False, must_exist: bool = True
) -> Callable[[_F], _F]:
    """Decorate a function whose first parameter is the path of the file it edits.

    The path is checked (see check_path), then the file stays locked for the
    whole call.

    Args:
        kind: Type the file must have.
        create: The function may start a new file.
        via_pcbnew: The function saves through KiCad's own code. That can also
            rewrite the .kicad_pro, so it is locked too, and an open KiCad
            editor is looked for here because atomic_write_text isn't used.
        must_exist: False leaves path checks to the function.
    """
    def decorate(fn: _F) -> _F:
        path_param = next(iter(inspect.signature(fn).parameters))

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not args and path_param not in kwargs:
                return fn(*args, **kwargs)  # raises the usual TypeError
            path = args[0] if args else kwargs[path_param]
            if must_exist:
                check_path(path, kind, create)
            paths = [path]
            if via_pcbnew:
                paths.append(Path(path).with_suffix(".kicad_pro"))
            with file_lock(*paths, operation=fn.__name__):
                result = fn(*args, **kwargs)
                if via_pcbnew:
                    note_if_open_in_kicad(path)
                return result

        return wrapper  # type: ignore[return-value]

    return decorate


# ── Files open in KiCad ─────────────────────────────────────────────────────

_warnings: ContextVar[list[str] | None] = ContextVar("kicad_mcp_warnings", default=None)

_SHEET_FILE_RE = re.compile(r'\(property\s+"Sheet ?file"\s+"((?:[^"\\]|\\.)*)"', re.IGNORECASE)


@contextlib.contextmanager
def collect_warnings() -> Iterator[list[str]]:
    """Gather warnings raised by edits made inside the block."""
    collected: list[str] = []
    token = _warnings.set(collected)
    try:
        yield collected
    finally:
        _warnings.reset(token)


def note_if_open_in_kicad(file_path: str | Path) -> None:
    """Record a warning if KiCad has the file that was just written open."""
    for lock_path in _kicad_locks(Path(file_path)):
        message = _open_warning(Path(file_path), lock_path)
        collected = _warnings.get()
        if collected is None:
            logger.warning(message)
        elif message not in collected:
            collected.append(message)


def _kicad_lock(path: Path) -> Path:
    """KiCad 8's lock file for an open board or root schematic (~NAME.EXT.lck).

    It holds {"hostname": ..., "username": ...}. KiCad also makes one for the
    .kicad_pro, but removes it as soon as the project has loaded, so that one
    doesn't show whether the project is open.
    """
    return path.with_name(f"~{path.name}.lck")


def _kicad_locks(path: Path) -> list[Path]:
    # KiCad locks the path as it was opened, which may be a symlink
    found: list[Path] = []
    for p in dict.fromkeys((Path(os.path.abspath(path)), Path(os.path.realpath(path)))):
        suffix = p.suffix.lower()
        if suffix in (".kicad_pro", ".kicad_dru"):
            candidates = [_kicad_lock(p.with_suffix(k.suffix)) for k in _KINDS]
        elif suffix in (BOARD.suffix, SCHEMATIC.suffix):
            candidates = [_kicad_lock(p)]
        else:
            return []
        found += [c for c in candidates if c.exists()]
        if suffix == SCHEMATIC.suffix and not found:
            found += _locks_of_parent_schematics(p)
    return list(dict.fromkeys(found))


def _locks_of_parent_schematics(sheet: Path) -> list[Path]:
    """Locks of open root schematics that use this sheet: KiCad locks only the root."""
    return [
        lock
        for folder in (sheet.parent, sheet.parent.parent)
        for lock in folder.glob(f"~*{SCHEMATIC.suffix}.lck")
        if _uses_sheet(lock.with_name(lock.name[1:-len(".lck")]), sheet)
    ]


def _uses_sheet(root: Path, sheet: Path) -> bool:
    target = os.path.realpath(sheet)
    pending, seen = [root], set()
    while pending:
        current = pending.pop()
        real = os.path.realpath(current)
        if real in seen:
            continue
        seen.add(real)
        try:
            text = current.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for name in _SHEET_FILE_RE.findall(text):
            child = current.parent / name
            if os.path.realpath(child) == target:
                return True
            pending.append(child)
    return False


def _open_warning(path: Path, lock_path: Path) -> str:
    opened = lock_path.name[1:-len(".lck")]
    holder = ""
    try:
        info = json.loads(lock_path.read_text(encoding="utf-8"))
        holder = f" by {info['username']} on {info['hostname']}"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if path.suffix.lower() in (".kicad_pro", ".kicad_dru"):
        action = "Close and reopen the project there"
    else:
        action = "Use File > Revert there"
    return (
        f"{path.name} was edited, but {opened} is open in KiCad{holder}. {action} before "
        "saving anything: KiCad still has the old version and saving would overwrite this "
        f"edit. If KiCad isn't running, it left {lock_path} behind after a crash and that "
        "file can be deleted."
    )
