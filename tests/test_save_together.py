"""Edits that change several files save all of them or none."""

import errno
import os
import sys

import pytest

from kicad_mcp import guard, schematic, sheets
from kicad_mcp.guard import atomic_write_texts
from tests.schematic_helpers import make_design, place


@pytest.fixture
def three(tmp_path):
    """Two existing files and one that is new."""
    old = [tmp_path / "a.txt", tmp_path / "b.txt"]
    for path in old:
        path.write_text(f"old {path.name}")
    return [*old, tmp_path / "c.txt"]


def fail_on_replace(monkeypatch, name, after=0):
    """Make os.replace fail when a file of this name is the target; after: skip so many."""
    real, seen = os.replace, []

    def replace(src, dst):
        if os.path.basename(dst) == name:
            seen.append(dst)
            if len(seen) > after:
                raise OSError(errno.ENOSPC, "No space left")
        real(src, dst)

    monkeypatch.setattr(guard.os, "replace", replace)


def contents(folder):
    return {p.name: p.read_text() for p in folder.iterdir()}


def test_all_are_written(three, tmp_path):
    atomic_write_texts((p, f"new {p.name}") for p in three)
    assert contents(tmp_path) == {n: f"new {n}" for n in ("a.txt", "b.txt", "c.txt")}


@pytest.mark.parametrize("failing", ["a.txt", "b.txt", "c.txt"])
@pytest.mark.parametrize("backwards", [False, True])
def test_failed_replace_undoes_the_others(three, tmp_path, monkeypatch, failing, backwards):
    before = contents(tmp_path)
    fail_on_replace(monkeypatch, failing)
    with pytest.raises(OSError, match="No space left"):
        atomic_write_texts([(p, "new") for p in (three[::-1] if backwards else three)])
    assert contents(tmp_path) == before  # and no temporary files


def test_failure_while_preparing_touches_nothing(three, tmp_path, monkeypatch):
    before = contents(tmp_path)
    monkeypatch.setattr(guard.shutil, "copy2",
                        lambda *a: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left")))
    with pytest.raises(OSError, match="No space"):
        atomic_write_texts([(p, "new") for p in three])
    assert contents(tmp_path) == before


def test_old_content_is_kept_if_it_cannot_be_put_back(three, tmp_path, monkeypatch):
    # a.txt is replaced, b.txt fails, and then a.txt can't be restored
    real, calls = os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) > 1:
            raise OSError(errno.ENOSPC, "No space left")
        real(src, dst)

    monkeypatch.setattr(guard.os, "replace", replace)
    with pytest.raises(RuntimeError, match=r"a\.txt .*old content") as error:
        atomic_write_texts([(p, "new") for p in three])
    kept = [p for p in tmp_path.glob(".kicad_mcp_*")]
    assert [p.read_text() for p in kept] == ["old a.txt"]
    assert str(kept[0]) in str(error.value)


def test_same_file_twice(three):
    with pytest.raises(ValueError, match="twice"):
        atomic_write_texts([(three[0], "x"), (three[0], "y")])
    assert three[0].read_text() == "old a.txt"


@pytest.mark.skipif(sys.platform == "win32", reason="no Unix permissions")
def test_permissions_are_kept_and_restored(three, monkeypatch):
    three[0].chmod(0o640)
    fail_on_replace(monkeypatch, "b.txt")
    with pytest.raises(OSError):
        atomic_write_texts([(p, "new") for p in three])
    assert three[0].stat().st_mode & 0o777 == 0o640


class TestDesigns:
    """The tools that edit several schematics, with the last file refusing to be saved."""

    def snapshot(self, folder):
        return {p.name: p.read_bytes() for p in folder.iterdir()}

    def test_annotate(self, tmp_path, monkeypatch):
        root, sub = make_design(tmp_path)
        place(root, "R?", 200, 100)
        place(sub, "R?", 200, 100)
        before = self.snapshot(tmp_path)
        names = sorted([os.path.basename(root), os.path.basename(sub)])
        fail_on_replace(monkeypatch, names[-1])
        with pytest.raises(OSError, match="No space left"):
            schematic.annotate(root, whole_design=True)
        assert self.snapshot(tmp_path) == before
        monkeypatch.undo()
        assert len(schematic.annotate(root, whole_design=True)["files"]) == 2

    def test_add_sheet(self, tmp_path, monkeypatch):
        root, _ = make_design(tmp_path)
        before = self.snapshot(tmp_path)
        fail_on_replace(monkeypatch, os.path.basename(root))
        with pytest.raises(OSError, match="No space left"):
            sheets.add_sheet(root, "New", "new.kicad_sch", 50, 200)
        assert self.snapshot(tmp_path) == before  # the new sheet's file is gone again


@pytest.mark.parametrize("platform,tries", [("win32", 3), ("linux", 1)])
def test_denied_access_is_retried_on_windows_only(three, monkeypatch, platform, tries):
    """Windows denies it while any other process has the file open."""
    real, calls = os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) < 3:
            raise PermissionError(errno.EACCES, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(guard.os, "replace", replace)
    monkeypatch.setattr(guard.sys, "platform", platform)
    if platform == "win32":
        guard.atomic_write_text(three[0], "new")
        assert three[0].read_text() == "new"
    else:
        with pytest.raises(PermissionError):
            guard.atomic_write_text(three[0], "new")
    assert len(calls) == tries
