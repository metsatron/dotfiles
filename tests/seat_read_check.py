"""Seat-read mode check (gap-ledger row 39).

A file a seat must load is only useful if the seat can open it, and that needs the file group-readable
AND every ancestor group-executable. Tonight three files landed 0600 under a umask-077 write (the
skills index, agents-bots.org, the reader) and each one looked like a missing file rather than a
permission wall. Directories created under a restrictive umask are repaired rather than inherited,
because os.umask is process-global and a mkdir silently keeps it.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Iterable

SEAT_FILE_MIN = 0o040   # group read
SEAT_DIR_MIN = 0o010    # group execute (traverse)
SEAT_WANTED_FILE = 0o640
SEAT_WANTED_DIR = 0o2750


class SeatReadViolation(SystemExit):
    """Raised as SystemExit so a landing step stops rather than warns."""


def _ancestors(path: Path, stop: Path) -> Iterable[Path]:
    """Ancestors strictly inside stop, nearest first.

    The root's own mode is deliberately not checked: a project root may legitimately be mode 0700
    (it belongs to its owner), while everything a seat loads lives below it and must be open.
    """
    current = path.parent
    stop_resolved = stop.resolve()
    while current.parent != current:
        if current.resolve() == stop_resolved:
            break
        yield current
        current = current.parent


def check(paths: Iterable[Path], *, root: Path) -> list[str]:
    """Return human-readable violations; empty means every path is seat-readable."""
    problems: list[str] = []
    root = root.resolve()
    for raw in paths:
        path = Path(raw)
        try:
            info = path.stat()
        except OSError as error:
            problems.append(f"{path}: unreadable ({error.strerror})")
            continue
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            if not mode & SEAT_DIR_MIN:
                problems.append(f"{path}: directory not group-executable ({oct(mode)})")
        elif not mode & SEAT_FILE_MIN:
            problems.append(f"{path}: file not group-readable ({oct(mode)})")
        for ancestor in _ancestors(path, root):
            try:
                amode = stat.S_IMODE(ancestor.stat().st_mode)
            except OSError:
                continue
            if not amode & SEAT_DIR_MIN:
                problems.append(f"{ancestor}: ancestor not group-executable ({oct(amode)}) for {path.name}")
                break
    return problems


def repair_dirs(dirs: Iterable[Path], *, mode: int = SEAT_WANTED_DIR) -> list[Path]:
    """Widen directories this step created; mkdir inherits the umask, chmod does not."""
    repaired: list[Path] = []
    for raw in dirs:
        path = Path(raw)
        if not path.is_dir():
            continue
        current = stat.S_IMODE(path.stat().st_mode)
        if not current & SEAT_DIR_MIN:
            os.chmod(path, current | mode)
            repaired.append(path)
    return repaired


def enforce(paths: Iterable[Path], *, root: Path) -> None:
    problems = check(paths, root=root)
    if problems:
        raise SeatReadViolation(
            "seat-read check failed:\n" + "\n".join("  " + p for p in problems)
        )
