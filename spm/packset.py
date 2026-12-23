"""Packs that include other packs.

packs.<name>.includes lists other packs. Attaching a pack attaches the packs it
includes too, transitively: a folder with `game-dev`, which includes `docs`,
gets both packs' skills and MCP servers, and each skill still shows the pack it
comes from. Cycles are refused when an include is added, and ignored when
reading a packs.json edited by hand.
"""
from __future__ import annotations

import os

from . import worktree


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def includes(data: dict, pack: str) -> list[str]:
    p = data["packs"].get(pack) or {}
    return [x for x in p.get("includes") or [] if x in data["packs"] and x != pack]


def expand(data: dict, names) -> list[str]:
    """names plus every pack they include, transitively, without repeats."""
    out: list[str] = []
    stack = list(reversed(list(names)))
    while stack:
        n = stack.pop()
        if n in out or n not in data["packs"]:
            continue
        out.append(n)
        stack.extend(reversed(includes(data, n)))
    return out


def direct(data: dict, folder) -> list[str]:
    nf = _norm(folder)
    return [n for n, p in data["packs"].items() if any(_norm(x) == nf for x in p.get("paths", []))]


def spelled(data: dict, path) -> str:
    """path as packs.json writes it. Git reports real paths, while packs.json
    can hold the same folder through a link or a Windows short name."""
    known = [x for p in data["packs"].values() for x in p.get("paths", [])] + list(data.get("folders") or {})
    n = _norm(path)
    if any(_norm(x) == n for x in known):
        return str(path)
    r = _norm(os.path.realpath(path))
    return next((x for x in known if _norm(os.path.realpath(x)) == r), str(path))


def worktrees(data: dict, folder) -> list[str]:
    """The git worktrees of folder, as packs.json writes them."""
    return [spelled(data, wt) for wt in worktree.linked(folder)]


def owners(data: dict, folder) -> list:
    """The folders whose packs and extras apply to folder: itself and, for a
    git worktree, its main checkout."""
    main = worktree.main_of(folder)
    return [folder, spelled(data, main)] if main else [folder]


def inherited(data: dict, folder) -> list[str]:
    """Packs a worktree gets from its main checkout and does not have itself."""
    own = direct(data, folder)
    return [n for o in owners(data, folder)[1:] for n in direct(data, o) if n not in own]


def active(data: dict, folder) -> list[str]:
    """Packs a folder gets: the ones attached to it (or, for a worktree, to its
    main checkout) and the ones they include."""
    return expand(data, direct(data, folder) + inherited(data, folder))


def brought_by(data: dict, folder) -> dict[str, list[str]]:
    """Packs a folder gets only through includes -> the attached packs that
    bring each one."""
    attached = direct(data, folder) + inherited(data, folder)
    out: dict[str, list[str]] = {}
    for a in attached:
        for n in expand(data, [a])[1:]:
            if n not in attached:
                out.setdefault(n, []).append(a)
    return out


def including(data: dict, pack: str) -> list[str]:
    """pack and every pack that includes it, directly or through others."""
    return [n for n in data["packs"] if pack in expand(data, [n])]


def folders_using(data: dict, pack: str) -> list[str]:
    """Folders whose links change when pack changes."""
    seen: dict[str, str] = {}
    for n in including(data, pack):
        for path in data["packs"][n].get("paths", []):
            seen.setdefault(_norm(path), path)
    return list(seen.values())


def derived_folders(data: dict, pack: str) -> list[dict]:
    """Folders that get pack only because another attached pack includes it:
    [{"folder": path, "via": [attached packs that bring it]}]. Folders where
    pack is attached directly are not listed."""
    own = {_norm(x) for x in data["packs"].get(pack, {}).get("paths", [])}
    out: dict[str, dict] = {}
    for n in including(data, pack):
        if n == pack:
            continue
        for path in data["packs"][n].get("paths", []):
            key = _norm(path)
            if key in own:
                continue
            out.setdefault(key, {"folder": path, "via": []})["via"].append(n)
    return sorted(out.values(), key=lambda d: d["folder"].lower())


def would_cycle(data: dict, pack: str, include: str) -> bool:
    return pack == include or pack in expand(data, [include])
