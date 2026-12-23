"""Git worktrees: which checkout a folder belongs to.

A worktree gets what its main checkout gets (see packset.owners), so a branch
checked out next to the project has the same skills. Read from the files git
keeps, without running git:
  <worktree>/.git                          a file: "gitdir: <main>/.git/worktrees/<id>"
  <main>/.git/worktrees/<id>/commondir     path to <main>/.git
  <main>/.git/worktrees/<id>/gitdir        path to <worktree>/.git
Submodules also have a .git file, but no commondir. Worktrees of a bare
repository have no main checkout. Neither counts here.
"""
from __future__ import annotations

import os
from pathlib import Path


def _norm(p) -> str:
    return os.path.normcase(os.path.realpath(p))


def _path_in(file: Path, base: Path, prefix: str = "") -> Path | None:
    """The path a git file holds, made absolute (git can write relative ones)."""
    try:
        text = file.read_text(encoding="utf8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith(prefix):
        return None
    text = text.removeprefix(prefix).strip()
    return Path(os.path.normpath(base / text)) if text else None


def main_of(folder) -> Path | None:
    """The main checkout of a linked worktree; None for any other folder."""
    folder = Path(folder)
    dotgit = folder / ".git"
    if not dotgit.is_file():
        return None
    entry = _path_in(dotgit, folder, "gitdir:")
    common = _path_in(entry / "commondir", entry) if entry else None
    if common is None or common.name != ".git" or not common.is_dir():
        return None
    back = _path_in(entry / "gitdir", entry)  # git's own record must point back here
    if back is None or _norm(back) != _norm(dotgit):
        return None
    return common.parent


def linked(folder) -> list[Path]:
    """The worktrees of a main checkout that exist on disk."""
    base = Path(folder) / ".git" / "worktrees"
    out = []
    try:
        entries = sorted(base.iterdir()) if base.is_dir() else []
    except OSError:
        return out
    for e in entries:
        dotgit = _path_in(e / "gitdir", e)
        if dotgit and (main := main_of(dotgit.parent)) and _norm(main) == _norm(folder):
            out.append(dotgit.parent)
    return sorted(out, key=lambda p: str(p).lower())


def others(folder) -> list[Path]:
    """Every other checkout of the same repository."""
    main = main_of(folder)
    top = main or Path(folder)
    return [p for p in ([main] if main else []) + linked(top) if _norm(p) != _norm(folder)]


def project_of(cwd: str) -> str:
    """The main checkout when cwd is in a worktree, else cwd itself."""
    p = Path(cwd)
    if not p.is_absolute():
        return cwd
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return str(main_of(d) or cwd)
    return cwd
