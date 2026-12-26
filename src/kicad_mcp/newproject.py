"""Create a KiCad project, and register libraries in its tables."""

from __future__ import annotations

import tempfile
from pathlib import Path

from . import cli, fab, hierarchy, libtables, pcb, project, schematic, validate
from .guard import atomic_write_text, atomic_write_texts, file_lock
from .sexp_parser import escape_sexp_string as esc
from .sexp_parser import parse, parse_file, write_file

_DESIGN_SUFFIXES = (".kicad_pro", ".kicad_sch", ".kicad_pcb")
_ORIGIN = 50.0  # mm; keeps the board clear of the drawing sheet's frame


def create_project(
    file_path: str,
    copper_layers: int = 2,
    outline: list[tuple[float, float]] | None = None,
    fab_preset: str | None = None,
) -> dict:
    """Create a project: settings, an empty schematic and an empty board.

    Args:
        file_path: The .kicad_pro to create. Its folder is created if needed.
        copper_layers: 2, 4, 6, ... Anything but 2 needs pcbnew.
        outline: Corners of the board outline in mm. No outline if omitted.
        fab_preset: Start with a manufacturer's limits; see fab.PRESETS.

    Raises FileExistsError if any of the files exists. Nothing is left
    behind when it fails.
    """
    target = Path(file_path)
    if target.suffix != ".kicad_pro":
        raise ValueError(f"Not a project file: {target} (expected a path ending in .kicad_pro).")
    files = [target.with_suffix(suffix) for suffix in _DESIGN_SUFFIXES]
    if validate.count(copper_layers, "copper_layers", minimum=2) % 2 or copper_layers > 32:
        raise ValueError(f"copper_layers must be an even number from 2 to 32, not {copper_layers}.")
    if outline is not None:
        outline = validate.points(outline, 3, "A board outline")
    preset = fab.get_preset(fab_preset) if fab_preset else None

    with tempfile.TemporaryDirectory(prefix="kicad_mcp_") as tmp:
        draft = Path(tmp) / target.name
        root = schematic._make_empty_schematic()
        write_file(str(draft.with_suffix(".kicad_sch")), root)
        settings = project.default_settings(target.stem)
        # KiCad lists the sheets here; the board editor names sheets by it
        settings["sheets"] = [[hierarchy.node_uuid(root), "Root"]]
        if preset:
            settings["board"]["design_settings"]["rules"].update(preset.rules)
        project._save(draft, settings)

        board = str(draft.with_suffix(".kicad_pcb"))
        write_file(board, pcb._make_empty_pcb())
        if copper_layers != 2:
            cli.set_copper_layers(board, copper_layers)
        if outline:
            pcb.set_board_outline(board, outline)

        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(*map(str, files), operation="create_project"):
            existing = [f.name for f in files if f.exists()]
            if existing:
                raise FileExistsError(
                    f"{', '.join(existing)} already exist(s) in {target.parent}; nothing was changed.")
            atomic_write_texts(
                (file, draft.with_suffix(file.suffix).read_text(encoding="utf-8")) for file in files)
    return {
        "project": str(files[0]), "schematic": str(files[1]), "board": str(files[2]),
        "copper_layers": copper_layers, "fab_preset": fab_preset,
    }


def rectangle(width: float, height: float) -> list[tuple[float, float]]:
    """Outline corners of a board of this size in mm, placed inside an A4 sheet's frame."""
    x1 = _ORIGIN + validate.size(width, "board_width")
    y1 = _ORIGIN + validate.size(height, "board_height")
    return [(_ORIGIN, _ORIGIN), (x1, _ORIGIN), (x1, y1), (_ORIGIN, y1)]


# ── Library tables ──────────────────────────────────────────────────────────

_KIND_BY_SUFFIX = {".kicad_sym": "symbol", ".pretty": "footprint"}
_TABLE_TAGS = {"symbol": "sym_lib_table", "footprint": "fp_lib_table"}


def add_library(
    file_path: str, library_path: str, name: str | None = None, description: str = "",
    replace: bool = False,
) -> dict:
    """Add a symbol or footprint library to the library table of a project.

    Args:
        file_path: Any file of the project.
        library_path: A .kicad_sym file or .pretty folder. A path inside the
            project, or relative to its folder, is stored with ${KIPRJMOD}, so
            that the project can move. Others, and paths with ${VARIABLES},
            are stored as given.
        name: Nickname, by default the file name without suffix.
        description: Text shown in KiCad's library manager. Double quotes
            become single ones: KiCad 10 can't read a table with them.
        replace: Point an existing nickname at this library instead of raising.
    """
    project_dir = libtables.find_project_dir(project.project_path(file_path))
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project folder not found: {project_dir}")
    uri = _table_uri(library_path, project_dir)
    library = Path(libtables.expand_path(uri, project_dir))
    kind = _KIND_BY_SUFFIX.get(library.suffix)
    if kind is None:
        raise ValueError(f"Not a KiCad library: {library} (expected a .kicad_sym file or a "
                         ".pretty folder).")
    _check_library(library, kind)
    name = library.stem if name is None else name
    if not name.strip() or any(c in name for c in ':/\\"\n'):
        raise ValueError(f"{name!r} can't be a library nickname: it must not be empty or contain "
                         "any of : / \\ \" or a line break.")

    table = project_dir / libtables._TABLE_FILES[kind]
    with file_lock(str(table), operation="add_library"):
        root = parse_file(str(table)) if table.exists() else None
        row = next((r for r in root.find_all("lib") if str(r.find_value("name")) == name),
                   None) if root else None
        status = "added"
        if row:
            old_uri = str(row.find_value("uri"))
            if (Path(libtables.expand_path(old_uri, project_dir)) == library
                    and not row.find("disabled")):
                status = "unchanged"
            elif not replace:
                raise ValueError(f"The project already has a {kind} library {name!r}, at "
                                 f"{old_uri}. Choose another name, or set replace.")
            else:
                status = "replaced"
        description = esc(description.replace('"', "'"))
        entry = (f'(lib (name "{esc(name)}")(type "KiCad")(uri "{esc(uri)}")(options "")'
                 f'(descr "{description}"))')
        if status == "replaced":
            root.children[next(i for i, c in enumerate(root.children) if c is row)] = parse(entry)
            write_file(str(table), root)
        elif status == "added":
            # As text, so that the lines of the other libraries stay as they are
            text = (table.read_text(encoding="utf-8") if root
                    else f"({_TABLE_TAGS[kind]}\n  (version 7)\n)\n")
            head, _, tail = text.rpartition(")")
            atomic_write_text(table, f"{head.rstrip()}\n  {entry}\n){tail}")
    result = {"status": status, "kind": kind, "name": name, "uri": uri, "table": str(table)}
    if (libtables.installed_dir(kind) / f"{name}{library.suffix}").exists():
        result["note"] = f"In this project it now hides KiCad's own {kind} library {name!r}."
    return result


def _table_uri(library_path: str, project_dir: Path) -> str:
    path = Path(library_path)
    if library_path.startswith("${"):
        return library_path
    if path.is_absolute():
        if not path.is_relative_to(project_dir):
            return path.as_posix()
        path = path.relative_to(project_dir)
    return f"${{KIPRJMOD}}/{path.as_posix()}"


def _check_library(library: Path, kind: str) -> None:
    if not library.exists():
        raise FileNotFoundError(f"Library not found: {library}")
    if kind == "footprint":
        if not library.is_dir():
            raise ValueError(f"{library} is not a folder of footprints.")
    elif not library.is_file() or parse_file(str(library)).tag != "kicad_symbol_lib":
        raise ValueError(f"{library} is not a KiCad symbol library.")
