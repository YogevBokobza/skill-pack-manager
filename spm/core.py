"""Model and file operations for skill packs.

packs.json holds the desired state:
  packs.<name>.skills  - skill folder names in the store
  packs.<name>.mcp     - MCP server names from the catalog (see spm/mcp.py)
  packs.<name>.paths   - project folders that get the pack
  folders.<path>.skills - extra single skills for one folder
  folders.<path>.mcp    - extra single MCP servers for one folder

The store and the MCP catalog come from a source (spm/sources.py): cc-switch,
or this program's own store in standalone mode.

The actual state is the set of links in <folder>/.claude/skills,
<folder>/.opencode/skills and <folder>/.agents/skills (junctions on Windows,
symlinks elsewhere). A link whose target is a direct child of the store is
"managed": this tool may create or remove it. Real folders and links that point
elsewhere belong to the project and are never touched.
"""
from __future__ import annotations

import copy
import functools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import insights, mcp, packset, repo, router, usage, worktree
from .osinfo import (APP_ROOT, HOME, NO_WINDOW, PROJECT_SKILL_DIRS as SKILL_DIRS, claude_cli, data_dir,
                     default_scan_roots, is_link, make_junction, make_worktree_link)
from .sources import CcSwitchSource

EXTRA = "+extra"
HIDDEN_DIR = ".skill-packs"  # earlier router layout; managed links found here are removed
PACK_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class UnsafeRemoval(Exception):
    """Raised when a path is not a managed junction and must not be removed."""


class OpError(Exception):
    """Raised when an operation's arguments are invalid."""


@dataclass
class Config:
    store: Path       # cc-switch skill store (used in cc-switch mode)
    packs: Path
    db: Path          # cc-switch database (used in cc-switch mode)
    data_dir: Path
    scan_roots: list[Path] = field(default_factory=list)
    claude_json: Path = HOME / ".claude.json"
    claude_cli: Path = field(default_factory=claude_cli)
    codex_global: Path = HOME / ".codex" / "config.toml"
    opencode_dir: Path = HOME / ".config" / "opencode"
    home: Path = HOME  # where agent session logs are read for usage counts
    gemini_home: Path | None = None  # default: <home>/.gemini
    gemini: bool = False  # manage Gemini CLI too (App decides: setting, else ~/.gemini exists)
    agents: tuple = ("claude", "opencode", "codex")  # the others switched on (Settings -> Agents)

    def __post_init__(self):
        if self.gemini_home is None:
            self.gemini_home = Path(self.home) / ".gemini"

    @classmethod
    def default(cls, scan_roots: list[str] | None = None) -> "Config":
        env = os.environ.get
        if env("SPM_SCAN_ROOTS"):
            scan_roots = env("SPM_SCAN_ROOTS").split(os.pathsep)
        # SPM_HOME points every agent folder at a sandbox (tests, demos). Claude
        # entries still go through the real `claude` CLI.
        home = Path(env("SPM_HOME", HOME))
        return cls(
            store=Path(env("SPM_STORE", home / ".cc-switch" / "skills")),
            packs=Path(env("SPM_PACKS", APP_ROOT / "packs.json")),
            db=Path(env("SPM_DB", home / ".cc-switch" / "cc-switch.db")),
            data_dir=data_dir(),
            scan_roots=[Path(r) for r in (scan_roots if scan_roots is not None else default_scan_roots()) if r.strip()],
            claude_json=Path(env("SPM_CLAUDE_JSON", home / ".claude.json")),
            claude_cli=claude_cli(),
            codex_global=Path(env("SPM_CODEX_GLOBAL", home / ".codex" / "config.toml")),
            opencode_dir=Path(env("SPM_OPENCODE_DIR", home / ".config" / "opencode")),
            home=home,
            gemini_home=Path(env("SPM_GEMINI_HOME", home / ".gemini")),
        )


# ---------------------------------------------------------------- path helpers

def norm(p) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _subdirs(d: Path) -> list[Path]:
    try:
        return sorted(c for c in d.iterdir() if c.is_dir() and not is_link(c) and not c.name.startswith("."))
    except OSError:
        return []


def is_within(child, parent) -> bool:
    c, p = norm(child), norm(parent)
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


class Stores:
    """Where link targets live: the skill store, plus the folder of generated
    pack routers. Either one counts as "ours" for links."""

    def __init__(self, store: Path, routers: Path | None = None):
        self.store, self.routers = Path(store), Path(routers) if routers else None
        self.pending: set[str] = set()  # routers being created (dry runs)

    @property
    def roots(self) -> tuple[Path, ...]:
        return (self.store, self.routers) if self.routers else (self.store,)

    def src(self, name: str) -> Path:
        if self.routers and ((self.routers / name / "SKILL.md").is_file() or name in self.pending):
            return self.routers / name
        return self.store / name

    def exists(self, name: str) -> bool:
        return name in self.pending or (self.src(name) / "SKILL.md").is_file()


def _roots(store) -> tuple[Path, ...]:
    if isinstance(store, Stores):
        return store.roots
    if isinstance(store, (tuple, list)):
        return tuple(store)
    return (store,)


def classify(entry: Path, store, ours: set[str] | None = None) -> str:
    """managed | foreign | own. store: a Path, a tuple of Paths, or Stores.
    ours: real_roots(store), when classifying many entries in one go."""
    if not is_link(entry):
        return "own"
    # realpath resolves every component, so the target's parent needs no second pass
    parent = norm(Path(os.path.realpath(entry)).parent)
    return "managed" if parent in (real_roots(store) if ours is None else ours) else "foreign"


def real_roots(store) -> set[str]:
    return {real(r) for r in _roots(store)}


def real(p) -> str:
    """Normalized real path: resolves symlinks and junctions in every component
    (macOS /var -> /private/var) and Windows 8.3 short names (RUNNER~1), so two
    spellings of one folder compare equal."""
    return norm(os.path.realpath(p))


def safe_unlink(entry: Path, store) -> None:
    """Remove a managed junction without touching its target.

    Refuses anything that is not a link into the store. os.rmdir removes a
    junction's reparse point only; on a real non-empty folder it fails, which is
    a second guard against deleting skill content.
    """
    if not is_link(entry):
        raise UnsafeRemoval(f"not a link: {entry}")
    if classify(entry, store) != "managed":
        raise UnsafeRemoval(f"link does not point into the store: {entry}")
    if os.path.isjunction(entry):
        os.rmdir(entry)
    else:
        os.unlink(entry)


# ------------------------------------------------------------- git excludes

def exclude_file(folder: Path) -> Path | None:
    try:
        r = subprocess.run(["git", "rev-parse", "--git-path", "info/exclude"], cwd=folder,
                           capture_output=True, text=True, creationflags=NO_WINDOW, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    p = Path(r.stdout.strip())
    return p if p.is_absolute() else folder / p


def update_excludes(folder: Path, add: set[str], remove: set[str]) -> None:
    # worktrees share one exclude file: a line goes when no checkout needs it
    remove = {ln for ln in remove if not any(os.path.lexists(d / ln.lstrip("/")) for d in worktree.others(folder))} \
        if remove else remove
    ex = exclude_file(folder)
    if ex is None:
        return
    lines = ex.read_text(encoding="utf8").splitlines() if ex.exists() else []
    have = set(lines)
    lines = [ln for ln in lines if ln not in remove]
    new = sorted(add - have)
    if new:
        lines += ["", "# skill-pack-manager"] + new
    if new or remove & have:
        ex.parent.mkdir(parents=True, exist_ok=True)
        ex.write_text("\n".join(lines) + "\n", encoding="utf8")


# ------------------------------------------------------------- packs.json data

def pack_folders(data: dict, pack: str) -> list[str]:
    return list(data["packs"][pack]["paths"])


def all_folders(data: dict) -> list[str]:
    seen: dict[str, str] = {}
    for p in data["packs"].values():
        for path in p["paths"]:
            seen.setdefault(norm(path), path)
    for path in data.get("folders", {}):
        seen.setdefault(norm(path), path)
    return sorted(seen.values(), key=str.lower)


def packs_of(data: dict, folder) -> list[str]:
    nf = norm(folder)
    return [n for n, p in data["packs"].items() if any(norm(x) == nf for x in p["paths"])]


def extras_of(data: dict, folder) -> list[str]:
    nf = norm(folder)
    for path, v in data.get("folders", {}).items():
        if norm(path) == nf:
            return list(v.get("skills", []))
    return []


def mcp_extras_of(data: dict, folder) -> list[str]:
    nf = norm(folder)
    for path, v in data.get("folders", {}).items():
        if norm(path) == nf:
            return list(v.get("mcp", []))
    return []


def share_summary(data: dict, folder):
    from . import share
    return share.manifest_summary(data, folder) if Path(folder).is_dir() else None


def router_name(pack: str) -> str:
    return router.name_for(pack)


def router_of(p: dict) -> dict | None:
    r = p.get("router")
    return r if isinstance(r, dict) and r.get("enabled") else None


def desired(data: dict, folder) -> dict[str, list[str]]:
    """Skills to link into the agents' skill folders. A pack with a router in
    "instead" mode contributes only its router here (see hidden())."""
    out: dict[str, list[str]] = {}
    for name in packset.active(data, folder):
        p = data["packs"][name]
        r = router_of(p)
        if r:
            out.setdefault(router_name(name), []).append(name)
        if not r or r.get("mode", "instead") == "alongside":
            for s in p["skills"]:
                out.setdefault(s, []).append(name)
    for owner in packset.owners(data, folder):
        for s in extras_of(data, owner):
            if EXTRA not in out.setdefault(s, []):
                out[s].append(EXTRA)
    return out


def routed(data: dict, folder) -> dict[str, list[str]]:
    """Skills a folder reaches only through a pack router ("instead" mode).
    They are not linked into the project: they live inside the router."""
    out: dict[str, list[str]] = {}
    for name in packset.active(data, folder):
        p = data["packs"][name]
        r = router_of(p)
        if r and r.get("mode", "instead") == "instead":
            for s in p["skills"]:
                out.setdefault(s, []).append(name)
    return out


ALL_AGENTS = ("claude", "opencode", "codex", "gemini")
# the project skills folder each agent gets links in; Codex and Gemini share one
AGENT_SKILL_DIR = {"claude": ".claude/skills", "opencode": ".opencode/skills",
                   "codex": ".agents/skills", "gemini": ".agents/skills"}


def skill_dirs_for(agents) -> tuple[str, ...]:
    """Skill folders that agents need, in SKILL_DIRS order."""
    want = {AGENT_SKILL_DIR[a] for a in agents if a in AGENT_SKILL_DIR}
    return tuple(d for d in SKILL_DIRS if d in want)


def actual(folder: Path, store) -> dict[str, dict[str, str]]:
    """skill -> {skill dir: managed|foreign|own}; includes the hidden dir"""
    out: dict[str, dict[str, str]] = {}
    ours = real_roots(store)
    for rel in (*SKILL_DIRS, HIDDEN_DIR):
        d = folder / rel
        if not d.is_dir():
            continue
        for entry in d.iterdir():
            if entry.is_dir() or is_link(entry):
                out.setdefault(entry.name, {})[rel] = classify(entry, store, ours)
    return out


def plan(data: dict, folder, store, dirs: tuple[str, ...] = SKILL_DIRS, have: dict | None = None) -> dict:
    """Links to add and remove so the folder matches packs.json. dirs: the
    skill folders of the agents that are on; managed links in the others are
    removed (an agent was switched off). have: actual(folder, store), if known."""
    stores = store if isinstance(store, Stores) else Stores(store)
    folder = Path(folder)
    want = desired(data, folder)
    res = {"folder": str(folder), "add": [], "remove": [], "conflicts": [], "missing": [], "warnings": [],
           "routed": sorted(routed(data, folder))}
    if not folder.is_dir():
        res["warnings"].append("folder does not exist; nothing will be linked")
        return res
    have = actual(folder, stores) if have is None else have
    for s in sorted(want):
        if not stores.exists(s):
            res["missing"].append(s)
            continue
        src = str(stores.src(s))
        for rel in dirs:
            kind = have.get(s, {}).get(rel)
            if kind is None:
                res["add"].append([rel, s, src])
            elif kind != "managed":
                res["conflicts"].append([rel, s, kind])
    for s, places in sorted(have.items()):
        for rel, kind in places.items():
            # links in .skill-packs/ came from an earlier router layout: always cleaned up
            wanted = rel != HIDDEN_DIR and rel in dirs and s in want
            if kind == "managed" and not wanted:
                res["remove"].append([rel, s])
    return res


def apply_plan(p: dict, store) -> list[str]:
    folder = Path(p["folder"])
    roots = Stores(store) if isinstance(store, Path) else store
    link = make_worktree_link if worktree.main_of(folder) else make_junction
    log, add_ex, rm_ex = [], set(), set()
    for rel, s, *target in p["add"]:
        (folder / rel).mkdir(parents=True, exist_ok=True)
        dst = folder / rel / s
        if dst.exists() or is_link(dst):
            continue
        src = Path(target[0]) if target else roots.src(s)
        if not any(real(src.parent) == real(r) for r in _roots(roots)):
            raise UnsafeRemoval(f"refusing to link outside the store: {src}")
        link(src, dst)
        add_ex.add(f"/{rel}/{s}")
        log.append(f"linked {rel}/{s}")
    for rel, s in p["remove"]:
        dst = folder / rel / s
        if not is_link(dst):
            continue
        safe_unlink(dst, roots)
        rm_ex.add(f"/{rel}/{s}")
        log.append(f"unlinked {rel}/{s}")
    if add_ex or rm_ex:
        update_excludes(folder, add_ex, rm_ex)
    return log


# ------------------------------------------------------------------ operations

def _check_skill(store: Path, skill: str) -> None:
    if not skill or "/" in skill or "\\" in skill or not (store / skill / "SKILL.md").is_file():
        raise OpError(f"skill not in the store: {skill!r}")


def _check_pack(data: dict, pack: str) -> dict:
    if pack not in data["packs"]:
        raise OpError(f"no such pack: {pack!r}")
    return data["packs"][pack]


def _check_folder(folder: str) -> str:
    if not folder or not Path(folder).is_dir():
        raise OpError(f"folder does not exist: {folder!r}")
    return os.path.normpath(folder)


def _drop_path(paths: list[str], folder) -> bool:
    nf = norm(folder)
    keep = [p for p in paths if norm(p) != nf]
    changed = len(keep) != len(paths)
    paths[:] = keep
    return changed


def _folder_entry(data: dict, folder) -> str | None:
    return next((k for k in data.get("folders", {}) if norm(k) == norm(folder)), None)


def _prune_folder(data: dict, key: str) -> None:
    entry = data["folders"][key]
    for kind in ("skills", "mcp"):
        if kind in entry and not entry[kind]:
            del entry[kind]
    if not entry:
        del data["folders"][key]


def _move_folder(data: dict, old: str, new: str) -> list[str]:
    """Point every entry of old (packs and extras) at new, where the project is
    now. If new has entries already, the two sets are combined."""
    if norm(old) not in {norm(f) for f in all_folders(data)}:
        raise OpError(f"folder is not in packs.json: {old!r}")
    if not Path(new).is_absolute():
        raise OpError(f"not a full path: {new!r}")
    new = _check_folder(new)
    if new == os.path.normpath(old):
        raise OpError("that is already the folder's path")
    both = {norm(old), norm(new)}
    for p in data["packs"].values():
        p["paths"] = list(dict.fromkeys(new if norm(x) in both else x for x in p["paths"]))
    if "folders" in data:
        moved: dict[str, dict] = {}
        for path, entry in data["folders"].items():
            key = new if norm(path) in both else path
            if key in moved:
                for kind in ("skills", "mcp"):
                    if entry.get(kind):
                        moved[key][kind] = list(dict.fromkeys(moved[key].get(kind, []) + entry[kind]))
            else:
                moved[key] = entry
        data["folders"] = moved
    # An old folder that is still there is cleaned up like a detached one, unless
    # it is a link to the new place: that would unlink what the project just got
    return [new, old] if Path(old).is_dir() and real(old) != real(new) else [new]


def mutate(data: dict, store: Path, op: str, a: dict, catalog=None) -> list[str]:
    """Change data in place; return the folders whose links may change."""
    packs = data["packs"]
    if op in ("pack_add_mcp", "pack_remove_mcp", "mcp_extra_add", "mcp_extra_remove"):
        name = a.get("mcp", "")
        if op in ("pack_add_mcp", "mcp_extra_add") and (catalog is None or name not in catalog):
            raise OpError(f"MCP server not in cc-switch: {name!r}")
        if op.startswith("pack_"):
            p = _check_pack(data, a["pack"])
            lst = p.setdefault("mcp", [])
            if op == "pack_add_mcp":
                if name not in lst:
                    lst.append(name)
            else:
                if name not in lst:
                    raise OpError(f"{name!r} is not in pack {a['pack']!r}")
                lst.remove(name)
            return packset.folders_using(data, a["pack"])
        folders = data.setdefault("folders", {})
        key = _folder_entry(data, a["folder"])
        if op == "mcp_extra_add":
            folder = _check_folder(a["folder"])
            key = key or folder
            lst = folders.setdefault(key, {}).setdefault("mcp", [])
            if name not in lst:
                lst.append(name)
            return [key]
        if key is None or name not in folders[key].get("mcp", []):
            raise OpError(f"{name!r} is not an extra MCP server of that folder")
        folders[key]["mcp"].remove(name)
        _prune_folder(data, key)
        return [a["folder"]]
    if op == "create_pack":
        name = a.get("pack", "")
        if not PACK_NAME.match(name):
            raise OpError("pack names use lowercase letters, digits and dashes")
        if name in packs:
            raise OpError(f"pack {name!r} already exists")
        packs[name] = {"skills": [], "mcp": [], "paths": []}
        return []
    if op == "delete_pack":
        _check_pack(data, a["pack"])
        users = [n for n in packset.including(data, a["pack"]) if n != a["pack"]]
        if users:
            raise OpError(f"{a['pack']!r} is included by {', '.join(users)}; remove it there first")
        folders = packset.folders_using(data, a["pack"])
        del packs[a["pack"]]
        return folders
    if op in ("pack_include", "pack_exclude"):
        p = _check_pack(data, a["pack"])
        inc = a.get("include", "")
        _check_pack(data, inc)
        lst = p.setdefault("includes", [])
        if op == "pack_include":
            if packset.would_cycle(data, a["pack"], inc):
                raise OpError(f"{inc!r} already includes {a['pack']!r}, directly or through other packs")
            if inc in lst:
                raise OpError(f"{a['pack']!r} already includes {inc!r}")
            lst.append(inc)
        else:
            if inc not in lst:
                raise OpError(f"{a['pack']!r} does not include {inc!r}")
            lst.remove(inc)
            if not lst:
                del p["includes"]
        return packset.folders_using(data, a["pack"])
    if op in ("pack_add_skill", "pack_remove_skill"):
        p = _check_pack(data, a["pack"])
        s = a["skill"]
        if op == "pack_add_skill":
            _check_skill(store, s)
            if s not in p["skills"]:
                p["skills"].append(s)
        else:
            if s not in p["skills"]:
                raise OpError(f"{s!r} is not in pack {a['pack']!r}")
            p["skills"].remove(s)
        return packset.folders_using(data, a["pack"])
    if op in ("pack_add_skills", "pack_remove_skills"):
        # bulk version from the Skills tab: one preview for many skills
        p = _check_pack(data, a["pack"])
        names = list(dict.fromkeys(a.get("skills") or []))
        if not names:
            raise OpError("select at least one skill")
        if op == "pack_add_skills":
            for s in names:
                _check_skill(store, s)
            new = [s for s in names if s not in p["skills"]]
            if not new:
                raise OpError(f"all selected skills are already in {a['pack']!r}")
            p["skills"] += new
        else:
            gone = [s for s in names if s in p["skills"]]
            if not gone:
                raise OpError(f"none of the selected skills is in {a['pack']!r}")
            p["skills"] = [s for s in p["skills"] if s not in gone]
        return packset.folders_using(data, a["pack"])
    if op == "attach":
        p = _check_pack(data, a["pack"])
        folder = _check_folder(a["folder"])
        if not any(norm(x) == norm(folder) for x in p["paths"]):
            p["paths"].append(folder)
        return [folder]
    if op == "detach":
        p = _check_pack(data, a["pack"])
        if not _drop_path(p["paths"], a["folder"]):
            raise OpError("that folder is not attached to the pack")
        return [a["folder"]]
    if op in ("extra_add", "extra_remove"):
        s = a["skill"]
        folders = data.setdefault("folders", {})
        key = _folder_entry(data, a["folder"])
        if op == "extra_add":
            _check_skill(store, s)
            folder = _check_folder(a["folder"])
            key = key or folder
            lst = folders.setdefault(key, {}).setdefault("skills", [])
            if s not in lst:
                lst.append(s)
            return [key]
        if key is None or s not in folders[key].get("skills", []):
            raise OpError(f"{s!r} is not an extra skill of that folder")
        folders[key]["skills"].remove(s)
        _prune_folder(data, key)
        return [a["folder"]]
    if op == "router_set":
        p = _check_pack(data, a["pack"])
        mode = a.get("mode", "instead")
        if mode not in ("instead", "alongside"):
            raise OpError("router mode is 'instead' or 'alongside'")
        if not p["skills"]:
            raise OpError("add skills to the pack before creating its router")
        name = router_name(a["pack"])
        if (store / name / "SKILL.md").is_file() or name in p["skills"]:
            raise OpError(f"a skill named {name!r} already exists in the store; rename the pack or that skill")
        p["router"] = {"enabled": True, "mode": mode}
        return packset.folders_using(data, a["pack"])
    if op == "router_remove":
        p = _check_pack(data, a["pack"])
        if not router_of(p):
            raise OpError(f"pack {a['pack']!r} has no router")
        p.pop("router", None)
        return packset.folders_using(data, a["pack"])
    if op == "mcp_update":
        if catalog is None or a.get("mcp", "") not in catalog:
            raise OpError(f"MCP server not in the catalog: {a.get('mcp', '')!r}")
        return [a["folder"]]
    if op == "move_folder":
        return _move_folder(data, a["folder"], a.get("to", ""))
    if op == "sync":
        return [a["folder"]]
    if op == "sync_all":
        return [f for f in all_folders(data) if Path(f).is_dir()]
    if op == "import_packs":
        from . import share
        try:
            b = share.parse(a.get("bundle"))
            folder = _check_folder(a["folder"]) if a.get("folder") else None
            return share.apply_packs(data, b, bool(a.get("replace")), folder)
        except share.ShareError as e:
            raise OpError(str(e)) from e
    raise OpError(f"unknown operation {op!r}")


# ----------------------------------------------------------------------- model

class Model:
    def __init__(self, cfg: Config, source=None):
        self.cfg = cfg
        self.source = source or CcSwitchSource(cfg.store, cfg.db)
        self.store = self.source.store
        self.stores = Stores(self.store, cfg.data_dir / "routers")
        self.routers = router.Routers(cfg.data_dir / "routers")
        self.lock = threading.Lock()
        on = set(cfg.agents) | ({"gemini"} if cfg.gemini else set())
        self.all_adapters = mcp.default_adapters(cfg.claude_json, cfg.claude_cli, cfg.codex_global, True)
        self.adapters = {k: v for k, v in self.all_adapters.items() if k in on}

    @property
    def agents(self) -> tuple[str, ...]:
        """The agents this program manages: claude, opencode, codex, and gemini when enabled."""
        return tuple(self.adapters)

    @property
    def skill_dirs(self) -> tuple[str, ...]:
        return skill_dirs_for(self.agents)

    def off_adapters(self) -> dict:
        """Adapters of agents that are off: their managed entries get removed."""
        return {k: v for k, v in self.all_adapters.items() if k not in self.adapters}

    def load(self) -> dict:
        try:
            data = json.loads(self.cfg.packs.read_text(encoding="utf8"))
        except FileNotFoundError:
            data = {}
        data.setdefault("packs", {})
        # "~/Projects/x" works in packs.json; it is stored expanded after the next save
        for p in data["packs"].values():
            p["paths"] = [os.path.expanduser(x) for x in p.get("paths", [])]
            p.setdefault("skills", [])
        if "folders" in data:
            data["folders"] = {os.path.expanduser(k): v for k, v in data["folders"].items()}
        return data

    def save(self, data: dict) -> None:
        if not data.get("folders"):
            data.pop("folders", None)
        if self.cfg.packs.exists():
            bk = self.cfg.data_dir / "backups"
            bk.mkdir(parents=True, exist_ok=True)
            shutil.copy2(self.cfg.packs, bk / f"packs-{time.strftime('%Y%m%d-%H%M%S')}.json")
            for old in sorted(bk.glob("packs-*.json"))[:-50]:
                old.unlink()
        self.cfg.packs.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cfg.packs.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
        os.replace(tmp, self.cfg.packs)

    def mcp_catalog(self) -> mcp.Catalog:
        return self.source.mcp_catalog()

    def full_plan(self, data: dict, folder, catalog: mcp.Catalog, have: dict | None = None,
                  tracked: mcp.Tracked | None = None, update: str | None = None) -> dict:
        return plan(data, folder, self.stores, self.skill_dirs, have) | \
            mcp.plan(data, folder, catalog, self.adapters, self.off_adapters(), tracked, update)

    def apply_full(self, p: dict, catalog: mcp.Catalog) -> list[str]:
        folder = Path(p["folder"])
        log = apply_plan(p, self.stores)
        if p["mcp_add"] or p["mcp_remove"] or p["mcp_update"]:
            mlog, created, deleted = mcp.apply(p, folder, catalog, {**self.off_adapters(), **self.adapters})
            log += mlog
            if created or deleted:
                update_excludes(folder, created, deleted)
        return log

    def run(self, op: str, args: dict, dry: bool = True) -> dict:
        with self.lock:
            catalog = self.mcp_catalog()
            before = self.load()
            after = copy.deepcopy(before)
            touched = mutate(after, self.store, op, args, catalog)
            if op == "router_set":  # the file is written on apply; plan as if it existed
                self.stores.pending.add(router_name(args["pack"]))
            try:
                seen, folders = set(), []
                # a change to a project reaches its worktrees too
                for f in [x for t in touched for x in (t, *packset.worktrees(before, t))]:
                    if norm(f) not in seen:
                        seen.add(norm(f))
                        folders.append(f)
                update = args["mcp"] if op == "mcp_update" else None
                plans = [self.full_plan(after, f, catalog, update=update) for f in folders]
            finally:
                self.stores.pending.clear()
            res = {"op": op, "dry": dry, "plans": plans, "warnings": [], "log": [], "errors": []}
            known = {norm(f) for f in all_folders(before)} - {norm(args.get("folder", ""))}
            if op == "move_folder" and norm(args["to"]) in known:
                res["warnings"].append(f"{touched[0]} is already in the list; the two folders' packs and extras are combined")
            if dry:
                return res
            if op == "router_set":
                self.write_router(after, args["pack"], args)
                res["log"].append(f"router {router_name(args['pack'])} saved")
            if after != before:
                self.save(after)
            for p in plans:
                try:
                    res["log"] += [f"{p['folder']}: {line}" for line in self.apply_full(p, catalog)]
                except (mcp.McpError, OSError) as e:
                    # packs.json is saved; a later Sync retries what is missing
                    res["errors"].append(f"{p['folder']}: {e}")
            if op == "move_folder":
                try:
                    self.trust_moved(after, touched[0], catalog)
                except (mcp.McpError, OSError) as e:
                    res["errors"].append(f"{touched[0]}: {e}")
            if op in ("router_remove", "delete_pack"):
                self.routers.delete(args["pack"])  # after its links are gone
            if op in ("pack_add_skill", "pack_remove_skill", "pack_add_skills", "pack_remove_skills") \
                    and router_of(after["packs"][args["pack"]]):
                self.write_router(after, args["pack"], {})  # keep the table in step with the pack
                res["log"].append(f"router {router_name(args['pack'])} updated")
            return res

    def trust_moved(self, data: dict, folder: str, catalog: mcp.Catalog) -> None:
        """Codex trusts projects by path. A config.toml that moved along with its
        project needs no new entry, so nothing else marks the new path trusted."""
        codex, want = self.adapters.get("codex"), mcp.desired(data, folder)
        if codex and any(name in want and places.get("codex") == "managed"
                         for name, places in mcp.actual(Path(folder), catalog, {"codex": codex}).items()):
            codex.trust(Path(folder))

    # -------------------------------------------------------------- routers

    def router_skills(self, data: dict, pack: str) -> list[dict]:
        info = self.source.skills()
        return [{"name": s, "description": (info.get(s) or {}).get("description", "")}
                for s in data["packs"][pack]["skills"]]

    def write_router(self, data: dict, pack: str, args: dict) -> bool:
        """Write using-<pack> from args (an edited draft) or from its saved meta,
        and mirror the pack's skills into its references/ folder.

        The index lists each skill's own description unless the user wrote an
        override ("routing"); overrides equal to the description are dropped.
        A template description that was never edited is regenerated; an edited
        or AI-written one is kept and marked stale when the skill set changes.
        Returns True when a file changed."""
        p = data["packs"][pack]
        mode = (router_of(p) or {}).get("mode", "instead")
        skills = self.router_skills(data, pack)
        names = [s["name"] for s in skills]
        descs = {s["name"]: router.one_line(s["description"]) for s in skills}
        meta = self.routers.meta(pack)
        meta.pop("saved_at", None)
        if args.get("description") is not None:
            meta = {"description": args["description"], "routing": args.get("routing") or {},
                    "note": args.get("note", ""), "writer": args.get("writer", "template"),
                    "edited": bool(args.get("edited")), "skills": names}
        elif not meta or (meta.get("writer") == "template" and not meta.get("edited")):
            meta = {**router.template(pack, skills), "note": meta.get("note", ""),
                    "routing": meta.get("routing", {}), "writer": "template", "edited": False, "skills": names}
        else:
            if set(meta.get("skills", [])) != set(names):
                meta["stale"] = True
            meta["skills"] = names
        meta["routing"] = {n: router.one_line(v) for n, v in (meta.get("routing") or {}).items()
                           if n in descs and router.one_line(v) and router.one_line(v) != descs[n]}
        changed = self.routers.sync_refs(pack, names, self.store)
        entries = [(n, meta["routing"].get(n) or descs[n] or n) for n in names]  # same as router_index
        text = router.render(pack, mode, meta["description"], entries, meta.get("note", ""))
        return self.routers.save(pack, text, {**meta, "pack": pack, "mode": mode}) or changed

    def router_index(self, data: dict, pack: str) -> list[tuple[str, str]]:
        """(skill, index line) pairs as the router's index shows them."""
        meta = self.routers.meta(pack)
        routing = meta.get("routing") or {}
        return [(s["name"], routing.get(s["name"]) or router.one_line(s["description"]) or s["name"])
                for s in self.router_skills(data, pack)]

    def refresh_routers(self, data: dict) -> None:
        """Keep routers in step with skills updated in the store (their
        <name>.md copies and index descriptions). Writes only what changed."""
        for name, p in data["packs"].items():
            if router_of(p):
                try:
                    old = self.routers.root / router.legacy_name(name)
                    if os.path.lexists(old) and router.legacy_name(name) != router_name(name):
                        router.remove_safely(old)  # projects re-link to using-<pack> on Sync
                    self.write_router(data, name, {})
                except OSError as e:
                    print(f"router {name}: {e}")

    def router_info(self, data: dict, pack: str) -> dict:
        r = router_of(data["packs"][pack]) or {}
        meta = self.routers.meta(pack)
        return {"enabled": bool(r), "mode": r.get("mode", "instead"), "exists": self.routers.read(pack) is not None,
                "writer": meta.get("writer"), "edited": bool(meta.get("edited")), "stale": bool(meta.get("stale")),
                "description": meta.get("description", ""), "routing": meta.get("routing", {}),
                "descriptions": {s["name"]: router.one_line(s["description"])
                                 for s in self.router_skills(data, pack)} if r else {},
                "note": meta.get("note", ""), "name": router_name(pack),
                "test": self.router_test_summary(pack)}

    def router_test_summary(self, pack: str) -> dict | None:
        from . import evaluate
        r = (evaluate.Store(self.cfg.data_dir / "router-tests").load(pack) or {}).get("result")
        if not r:
            return None
        s = r["summary"]
        return {"ok": s["ok"], "cases": s["cases"], "at": r["at"], "opened": s["opened"],
                "should_open": s["should_open"], "picked": s["picked"]}

    # ---------------------------------------------------------------- views

    def on(self, clients) -> list[str]:
        """clients limited to the agents that are on (cc-switch lists them all)."""
        return [c for c in clients or [] if c in self.adapters]

    def catalog(self, data: dict) -> list[dict]:
        try:
            rows = self.source.skills()
        except sqlite3.Error:
            rows = {}
        in_packs: dict[str, list[str]] = {}
        for name, p in data["packs"].items():
            for s in p["skills"]:
                in_packs.setdefault(s, []).append(name)
        extra_count: dict[str, int] = {}
        for v in data.get("folders", {}).values():
            for s in v.get("skills", []):
                extra_count[s] = extra_count.get(s, 0) + 1
        out = []
        for d, r in sorted(rows.items()):
            src = r.get("source") or {}
            out.append({"dir": d, "name": r["name"], "description": (r.get("description") or "")[:400],
                        "tokens": insights.tokens(r["name"], r.get("description") or ""),
                        "core": bool(self.on(r.get("global"))), "global": self.on(r.get("global")),
                        "source": r.get("source"), "updated_at": r.get("updated_at"),
                        "web_url": repo.web_url(src.get("url"), src.get("ref"), src.get("path")),
                        "packs": in_packs.get(d, []), "extra_folders": extra_count.get(d, 0),
                        "registered": r.get("registered", True)})
        return out

    def folder_view(self, data: dict, folder: str, catalog: mcp.Catalog | None = None, cost: bool = True) -> dict:
        """cost: include the context cost, which reads every listed SKILL.md."""
        f = Path(folder)
        want, hide = desired(data, f), routed(data, f)
        have = actual(f, self.stores) if f.is_dir() else {}
        skills = []
        for s in sorted(set(want) | set(hide) | set(have)):
            all_places = have.get(s, {})
            places = {r: k for r, k in all_places.items() if r != HIDDEN_DIR}
            managed = [r for r, k in places.items() if k == "managed" and r in self.skill_dirs]
            if s in want:
                status = "ok" if len(managed) == len(self.skill_dirs) else "partial" if managed else "missing"
                if any(k != "managed" for r, k in places.items() if r in self.skill_dirs):
                    status = "conflict"
            elif s in hide:
                status = "routed" if self.stores.exists(s) else "missing"
            elif managed or all_places.get(HIDDEN_DIR) == "managed":
                status = "stray"
            else:
                status = "own"
            skills.append({"skill": s, "sources": want.get(s, []) or hide.get(s, []), "status": status,
                           "router": s.endswith("-router") and s in want and (self.stores.routers / s).is_dir(),
                           "dirs": all_places})
        catalog = catalog or self.mcp_catalog()
        tracked = mcp.Tracked(f, self.adapters)
        p = self.full_plan(data, f, catalog, have, tracked)
        own, inherited = packs_of(data, f), packset.inherited(data, f)
        main = next(iter(packset.owners(data, f)[1:]), None)
        return {"folder": folder, "exists": f.is_dir(), "packs": own,
                "via": [n for n in packset.active(data, f) if n not in own and n not in inherited],
                "worktree_of": main, "inherited": inherited,
                "inherited_extras": extras_of(data, main) if main else [],
                "via_from": packset.brought_by(data, f),
                "manifest": share_summary(data, f),
                "extras": extras_of(data, f), "mcp_extras": mcp_extras_of(data, f), "skills": skills,
                "inherited_mcp": mcp_extras_of(data, main) if main else [],
                "mcp": self.mcp_view(data, f, catalog, p, tracked),
                "cost": insights.folder_cost(self, data, f) if cost else {},
                "in_sync": not (p["add"] or p["remove"] or p["mcp_add"] or p["mcp_remove"]), "plan": p}

    def mcp_view(self, data: dict, f: Path, catalog: mcp.Catalog, p: dict, tracked: mcp.Tracked) -> list[dict]:
        if not f.is_dir():
            return []
        want = mcp.desired(data, f)
        have = mcp.actual(f, catalog, self.adapters, tracked)
        skipped = {(w.split(" skipped for ")[0], w.split(" skipped for ")[1].split(":")[0])
                   for w in p["mcp_warnings"] if " skipped for " in w}
        differs = {}
        for c, name, fields in p["mcp_differs"]:
            differs.setdefault(name, {})[c] = fields
        out = []
        for name in sorted(set(want) | set(have)):
            clients = have.get(name, {})
            managed = [c for c, k in clients.items() if k == "managed"]
            expected = [c for c in self.adapters if (name, c) not in skipped]
            if name in want:
                if name not in catalog:
                    status = "unknown"
                elif any(k != "managed" for k in clients.values()):
                    status = "conflict"
                else:
                    status = "ok" if set(expected) <= set(managed) else "partial" if managed else "missing"
                    if status == "ok" and name in differs:
                        status = "differs"
            elif managed:
                status = "stray"
            else:
                status = "own"
            out.append({"name": name, "sources": want.get(name, []), "status": status, "clients": clients,
                        "differs": differs.get(name, {}),
                        "global": self.on(catalog.servers[name]["global"]) if name in catalog else []})
        return out

    def state(self) -> dict:
        data = self.load()
        with self.lock:
            self.refresh_routers(data)
        catalog = self.mcp_catalog()
        folders = []
        for path in all_folders(data):
            v = self.folder_view(data, path, catalog, cost=False)
            counts: dict[str, int] = {}
            for s in v["skills"] + v["mcp"]:
                counts[s["status"]] = counts.get(s["status"], 0) + 1
            folders.append({"folder": path, "exists": v["exists"], "packs": v["packs"], "via": v["via"],
                            "via_from": v["via_from"],
                            "extras": v["extras"], "mcp_extras": v["mcp_extras"],
                            "mcp": [m["name"] for m in v["mcp"] if m["sources"]],
                            "in_sync": v["in_sync"], "counts": counts,
                            "worktrees": self.worktrees(data, path, catalog)})
        packs = [{"name": n, "skills": p["skills"], "mcp": p.get("mcp", []), "paths": p["paths"],
                  "includes": packset.includes(data, n),
                  "included_by": [x for x in data["packs"] if n in packset.includes(data, x)],
                  "derived_paths": packset.derived_folders(data, n),
                  "router": self.router_info(data, n)}
                 for n, p in data["packs"].items()]
        in_packs: dict[str, list[str]] = {}
        for n, p in data["packs"].items():
            for m in p.get("mcp", []):
                in_packs.setdefault(m, []).append(n)
        extra_count: dict[str, int] = {}
        for v in data.get("folders", {}).values():
            for m in v.get("mcp", []):
                extra_count[m] = extra_count.get(m, 0) + 1
        servers = [catalog.public(n) | {"global": self.on(catalog.servers[n]["global"]),
                                        "packs": in_packs.get(n, []), "extra_folders": extra_count.get(n, 0)}
                   for n in sorted(catalog.servers, key=str.lower)]
        return {"packs": packs, "folders": folders, "skills": self.catalog(data), "mcp": servers,
                "mode": self.source.mode, "editable": self.source.editable, "agents": list(self.agents),
                "skill_dirs": list(self.skill_dirs),
                "config": {"packs": str(self.cfg.packs), "store": str(self.store),
                           "data": str(self.cfg.data_dir),
                           "scan_roots": [str(r) for r in self.cfg.scan_roots]}}

    def worktrees(self, data: dict, folder: str, catalog: mcp.Catalog) -> list[dict]:
        """The folder's git worktrees and whether each has what it should."""
        def in_sync(wt: str) -> bool:
            p = plan(data, wt, self.stores, self.skill_dirs)
            if p["add"] or p["remove"]:
                return False
            p = mcp.plan(data, wt, catalog, self.adapters, self.off_adapters())
            return not (p["mcp_add"] or p["mcp_remove"])

        found = packset.worktrees(data, folder)
        if not found:
            return []
        with ThreadPoolExecutor(8) as pool:  # each one waits for a git process
            return [{"folder": wt, "in_sync": ok} for wt, ok in zip(found, pool.map(in_sync, found))]

    # ----------------------------------------------------------------- scan

    def scan(self, max_depth: int = 3) -> list[dict]:
        """Projects under the scan roots: git repositories, game engine
        projects, and folders that hold linked skills. Each gets tags (engine,
        language, framework) and the packs that fit it."""
        data = self.load()
        skip = {"node_modules", "Library", "Temp", "Logs", "obj", "bin", "Build", "Builds",
                "Intermediate", "Saved", "DerivedDataCache", "Binaries", "Packages", "venv"}
        found, seen = [], set()
        engines = {"unity", "unreal", "godot"}

        def kind_of(d: Path) -> str | None:
            for name, test in insights.ENGINES:
                try:
                    if test(d):
                        return name
                except OSError:
                    return None
            return None

        def project_tags(root: Path, sub: Path | None) -> list[str]:
            tags = insights.tags_of(root)
            # a monorepo keeps its parts one level down: client/, server/, web/
            for c in ([sub] if sub else []) + [x for x in _subdirs(root) if x.name not in skip][:30]:
                for t in insights.tags_of(c):
                    if t not in tags:
                        tags.append(t)
            return tags

        def has_links(d: Path) -> bool:
            for rel in SKILL_DIRS:
                sd = d / rel
                if sd.is_dir():
                    try:
                        if any(classify(e, self.stores) == "managed" for e in sd.iterdir()):
                            return True
                    except OSError:
                        pass
            return False

        def walk(d: Path, depth: int):
            try:
                children = [c for c in d.iterdir() if c.is_dir() and not is_link(c)]
            except OSError:
                return
            for c in children:
                if c.name.startswith(".") or c.name in skip:
                    continue
                k = kind_of(c)
                links = has_links(c)
                repo_root = (c / ".git").exists()
                if k or links or repo_root:
                    # a Unity project in <repo>\client belongs to the repo root,
                    # where agents start
                    root = c if repo_root or not (c.parent / ".git").exists() else c.parent
                    if norm(root) in seen:
                        continue
                    seen.add(norm(root))
                    sub = c if root != c else None
                    if not k and sub is None:  # <repo>/client holding the Unity project
                        sub = next((x for x in _subdirs(root) if x.name not in skip and kind_of(x)), None)
                        k = kind_of(sub) if sub else None
                    tags = project_tags(root, sub)
                    kind = k or next((t for t in tags if t in engines), None) or (tags[0] if tags else "other")
                    found.append({"folder": str(root), "kind": kind, "tags": tags,
                                  "subdir": sub.name if sub else None,
                                  "worktree": (root / ".git").is_file(),
                                  "packs": packs_of(data, root) + packset.inherited(data, root),
                                  "extras": extras_of(data, root),
                                  "has_links": links or has_links(root),
                                  "manifest": (root / ".skillpacks.json").is_file()})
                    continue  # a project's own subfolders are not separate projects
                if depth < max_depth:
                    walk(c, depth + 1)

        for root in self.cfg.scan_roots:
            if root.is_dir():
                walk(root, 1)
        tags_by_folder = {norm(p["folder"]): p["tags"] for p in found}
        for path in all_folders(data):  # folders outside the scan roots teach the matcher too
            if norm(path) not in tags_by_folder and Path(path).is_dir():
                tags_by_folder[norm(path)] = project_tags(Path(path), None)
        for p in found:
            p["suggested"] = [s for s in insights.suggest_packs(p["tags"], data, tags_by_folder)
                              if s["pack"] not in p["packs"]]
        return sorted(found, key=lambda x: x["folder"].lower())

    # ---------------------------------------------------------------- usage

    def usage(self) -> dict:
        """Count skill use in past Claude Code, OpenCode and Codex sessions."""
        skills = self.source.skills()
        by_name = {r["name"]: d for d, r in skills.items()}
        names = set(skills) | set(by_name)
        raw = usage.collect(names, self.cfg.home, self.cfg.gemini_home if "gemini" in self.agents else None,
                            set(self.agents))
        data = self.load()

        @functools.cache
        def project(cwd: str) -> str:
            main = worktree.project_of(cwd)
            return cwd if main == cwd else packset.spelled(data, main)

        out: dict = {"_since": raw.pop("_since", None)}
        raw.pop("_counted", None)
        for name, u in raw.items():
            d = name if name in skills else by_name.get(name)
            if not d:
                continue
            cur = out.setdefault(d, {"uses": 0, "last": "", "where": [], "folders": [], "agents": {},
                                     "router": 0, "days": {}})
            cur["uses"] += u["uses"]
            cur["last"] = max(cur["last"], u["last"])
            cur["router"] += u["router"]
            for key in ("agents", "days"):
                for k, n in u[key].items():
                    cur[key][k] = cur[key].get(k, 0) + n
            merged = {f: [n, last] for f, n, last in cur["folders"]}
            for f, n, last in u["folders"]:
                f = project(f)  # work in a worktree is work on the project
                m = merged.setdefault(f, [0, "?"])
                m[0] += n
                m[1] = last if m[1] == "?" or (last != "?" and last > m[1]) else m[1]
            cur["folders"] = sorted(([f, n, last] for f, (n, last) in merged.items()), key=lambda x: -x[1])
            cur["where"] = [f[:2] for f in cur["folders"][:3]]
            cur["days"] = dict(sorted(cur["days"].items()))
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.data_dir / "usage.json").write_text(json.dumps(out), encoding="utf8")
        return out

    def insights(self, days: int = 60) -> dict:
        """Context cost per agent and folder, and cleanup suggestions."""
        data = self.load()
        return {"costs": insights.costs(self, data), "days": days,
                "suggestions": insights.suggestions(self, data, self.cached_usage(), days)}

    def cached_usage(self) -> dict:
        f = self.cfg.data_dir / "usage.json"
        try:
            return json.loads(f.read_text(encoding="utf8")) | {"_at": f.stat().st_mtime}
        except (OSError, ValueError):
            return {}
