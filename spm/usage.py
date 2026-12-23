"""Count how often each skill was used in past agent sessions. Read-only.

  Claude Code  ~/.claude/projects/**/*.jsonl   Skill tool calls and /slash commands
  OpenCode     ~/.local/share/opencode/opencode.db   tool calls named "skill". OpenCode
               moved them twice (table part, then session_message, then
               session_part) and copied old calls over, so all three are read
               and a call found twice counts once
  Codex        ~/.codex/sessions/**/*.jsonl    reads of .../skills/<name>/SKILL.md
  Gemini CLI   ~/.gemini/tmp/<project>/chats/*.json[l]   activate_skill tool calls
               (~/.gemini/projects.json maps project folders to <project>)

When OpenCode runs a session through Claude Code, both write the call down, with
the same call id. It counts once, as OpenCode; the Claude Code log is used only
for calls the OpenCode database does not have.

Skills behind a pack router are not called by name: the agent reads
using-<pack>/references/<name>/<name>.md. Those reads count too, with
via "router".
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

SKILL_CALL = re.compile(r'"name":"Skill","input":\{"skill":"([^"]+)"')
SLASH = re.compile(r"<command-name>/([A-Za-z0-9_:.-]+)</command-name>")
CODEX_READ = re.compile(r"skills[\\/]+([A-Za-z0-9_.-]+)[\\/]+SKILL\.md")
# using-<pack>/references/<name>/<name>.md, with / or (JSON-escaped) \ separators
ROUTER_READ = re.compile(r"using-[a-z0-9-]+[\\/]+references[\\/]+([A-Za-z0-9_.-]+)[\\/]+\1\.md")
CWD = re.compile(r'"cwd":"([^"]+)"')
GEMINI_CALL = re.compile(r'"name"\s*:\s*"activate_skill"[^{}]*?"args"\s*:\s*\{[^{}]*?"name"\s*:\s*"([^"]+)"')
TIMESTAMP = re.compile(r'"(?:timestamp|startTime)"\s*:\s*"(\d{4}-\d{2}-\d{2})')
BRIDGE = "mcp__opencode__"  # OpenCode's tools as a Claude Code session names them
AGENTS = ("claude", "opencode", "codex", "gemini")


def _first_cwd(line: str, cwd):
    if cwd is None and '"cwd":"' in line:
        m = CWD.search(line)
        return m.group(1).replace("\\\\", "\\") if m else None
    return cwd


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def events(names: set[str], home: Path | None = None,
           gemini_home: Path | None = None) -> tuple[list[tuple], str | None]:
    """Every use of a skill in names: (skill, day, cwd, agent, via), via being
    "call" or "router". Also returns the earliest day the logs cover, or None."""
    home = home or Path.home()
    out: list[tuple] = []
    first: list[str] = []

    def add(skill: str, day: str, cwd, agent: str, via: str = "call"):
        skill = skill.split(":")[-1]  # plugin:skill
        if skill in names:
            out.append((skill, day, cwd or "?", agent, via))

    def oldest(files):
        try:
            first.append(_day(min(f.stat().st_mtime for f in files)))
        except (ValueError, OSError):
            pass

    # first, so calls that the Claude Code logs repeat can be recognized
    opencode_calls = _opencode(home / ".local" / "share" / "opencode" / "opencode.db", add, first)

    claude = list((home / ".claude" / "projects").rglob("*.jsonl"))
    oldest(claude)
    for f in claude:
        cwd = None
        try:
            with f.open(encoding="utf8", errors="ignore") as fh:
                for line in fh:
                    cwd = _first_cwd(line, cwd)
                    if f'"name":"{BRIDGE}' in line:
                        _bridged(line, cwd, opencode_calls, add)
                        continue
                    skill, read = '"name":"Skill"' in line or "<command-name>/" in line, "references" in line
                    if not (skill or read):
                        continue
                    m = re.search(r'"timestamp":"([^"]{10})', line)
                    day = m.group(1) if m else "?"
                    if skill:
                        for m in [*SKILL_CALL.finditer(line), *SLASH.finditer(line)]:
                            add(m.group(1), day, cwd, "claude")
                    if read and '"type":"tool_use"' in line:
                        for s in set(ROUTER_READ.findall(line)):
                            add(s, day, cwd, "claude", "router")
        except OSError:
            pass

    codex = list((home / ".codex" / "sessions").rglob("*.jsonl"))
    oldest(codex)
    for f in codex:
        cwd, seen, routed = None, set(), set()
        day = "-".join(p.name for p in (f.parent.parent.parent, f.parent.parent, f.parent))
        try:
            with f.open(encoding="utf8", errors="ignore") as fh:
                for line in fh:
                    cwd = _first_cwd(line, cwd)
                    if '"type":"function_call"' in line or '"type":"custom_tool_call"' in line:
                        seen.update(CODEX_READ.findall(line))
                        routed.update(ROUTER_READ.findall(line))
        except OSError:
            pass
        for s in seen:
            add(s, day, cwd, "codex")
        for s in routed - seen:
            add(s, day, cwd, "codex", "router")

    if gemini_home is not None:
        _gemini(gemini_home, add, oldest)

    first += [r[1] for r in out if r[1] != "?"]
    return out, (min(first) if first else None)


def _record(tool: str, inp, day: str, cwd, agent: str, add) -> None:
    """Count one OpenCode tool call: the skill tool, or a read behind a router."""
    if not isinstance(inp, dict):
        return
    if tool == "skill":
        name = inp.get("id") or inp.get("name")  # OpenCode 2 calls it id
        if isinstance(name, str):
            add(name, day, cwd, agent)
    elif tool == "read":
        for s in set(ROUTER_READ.findall(json.dumps(inp))):
            add(s, day, cwd, agent, "router")


def _bridged(line: str, cwd, counted: set[str], add) -> None:
    """OpenCode tool calls in a Claude Code log line, unless already counted."""
    try:
        blocks = json.loads(line)["message"]["content"]
    except (ValueError, KeyError, TypeError):
        return
    m = re.search(r'"timestamp":"([^"]{10})', line)
    for b in blocks if isinstance(blocks, list) else []:
        if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("id") in counted:
            continue
        tool = str(b.get("name") or "")
        if tool.startswith(BRIDGE):
            _record(tool.removeprefix(BRIDGE), b.get("input"), m.group(1) if m else "?", cwd, "opencode", add)


def _opencode(db: Path, add, first: list[str]) -> set[str]:
    """Count skill calls in OpenCode's database. Returns the ids of the calls seen."""
    calls: set[str] = set()
    if not db.exists():
        return calls
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error:
        return calls
    seen: set[tuple] = set()  # (session, call id): ids are unique only within a session
    dirs: dict[str, str] = {}

    def call(session, cid, tool, inp, ms):
        if tool not in ("skill", "read"):
            return
        if cid:
            if (session, cid) in seen:
                return
            seen.add((session, cid))
            calls.add(cid)
        _record(tool, inp, _day(ms / 1000), dirs.get(session), "opencode", add)

    def query(sql: str):
        """Rows, or nothing when this OpenCode version lacks the table."""
        try:
            yield from con.execute(sql)
        except sqlite3.Error:
            return

    def parsed(data) -> dict:
        try:
            j = json.loads(data)
        except (ValueError, TypeError):
            return {}
        return j if isinstance(j, dict) else {}

    def state_input(j: dict):
        st = j.get("state")
        return st.get("input") if isinstance(st, dict) else None

    try:
        for table in ("session", "session_v2"):
            for sid, d, ms in query(f"select id, directory, time_created from {table}"):
                dirs[sid] = d
                if ms:
                    first.append(_day(ms / 1000))
        for sid, ms, data in query("select session_id, time_created, data from session_part where type = 'tool' "
                                   "and (data like '%\"skill\"%' or data like '%references%')"):
            j = parsed(data)
            call(sid, j.get("id"), j.get("name"), state_input(j), ms)
        for sid, ms, data in query("select session_id, time_created, data from session_message where type = 'assistant' "
                                   "and (data like '%\"skill\"%' or data like '%references%')"):
            content = parsed(data).get("content")
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool":
                    call(sid, b.get("id"), b.get("name"), state_input(b), ms)
        for sid, ms, data in query("select session_id, time_created, data from part where "
                                   "data like '%\"tool\":\"skill\"%' "
                                   "or (data like '%\"tool\":\"read\"%' and data like '%references%')"):
            j = parsed(data)
            call(sid, j.get("callID"), j.get("tool"), state_input(j), ms)
    finally:
        con.close()
    return calls


def _gemini(gh: Path, add, oldest) -> None:
    """Gemini CLI keeps one file per session under tmp/<project>/chats/. The
    project folder is named by a slug (projects.json maps folder -> slug) or,
    in older versions, by the SHA-256 of the folder path."""
    try:
        reg = json.loads((gh / "projects.json").read_text(encoding="utf8")).get("projects") or {}
    except (OSError, ValueError, AttributeError):
        reg = {}
    folder_of = {slug: path for path, slug in reg.items() if isinstance(slug, str)}
    for path in list(reg):
        folder_of[hashlib.sha256(path.encode()).hexdigest()] = path
    files = [f for f in (gh / "tmp").glob("*/chats/*") if f.suffix in (".json", ".jsonl")]
    oldest(files)
    for f in files:
        cwd = folder_of.get(f.parent.parent.name)
        try:
            text = f.read_text(encoding="utf8", errors="ignore")
        except OSError:
            continue
        m = TIMESTAMP.search(text)
        day = m.group(1) if m else _day(f.stat().st_mtime)
        # jsonl: one record per line, each with its own timestamp; json: one object
        for chunk in (text.splitlines() if f.suffix == ".jsonl" else [text]):
            if "activate_skill" not in chunk and "references" not in chunk:
                continue
            t = TIMESTAMP.search(chunk)
            d = t.group(1) if t else day
            for s in GEMINI_CALL.findall(chunk):
                add(s, d, cwd, "gemini")
            for s in set(ROUTER_READ.findall(chunk)):
                add(s, d, cwd, "gemini", "router")


def summarize(rows: list[tuple]) -> dict:
    """Totals for one skill's events."""
    days = [d for _, d, _, _, _ in rows if d != "?"]
    last_in: dict[str, str] = {}
    for _, d, c, _, _ in rows:
        if d != "?" and d > last_in.get(c, ""):
            last_in[c] = d
    folders = [[c, n, last_in.get(c, "?")] for c, n in collections.Counter(c for _, _, c, _, _ in rows).most_common()]
    agents = collections.Counter(a for _, _, _, a, _ in rows)
    by_day = collections.Counter(days)
    return {"uses": len(rows), "last": max(days) if days else "?",
            "where": [f[:2] for f in folders[:3]], "folders": folders,
            "agents": dict(agents), "router": sum(1 for r in rows if r[4] == "router"),
            "days": dict(sorted(by_day.items()))}


def collect(names: set[str], home: Path | None = None, gemini_home: Path | None = None,
            agents: set[str] | None = None) -> dict[str, dict]:
    """names: skill folder names and skill names to count. Returns
    {name: {"uses", "last": "YYYY-MM-DD", "where": top 3 [folder, count],
    "folders": all [folder, count, last day], "agents": {agent: n}, "router": n,
    "days": {day: n}}} plus "_since": the earliest day the logs cover."""
    rows, since = events(names, home, gemini_home)
    if agents is not None:  # only the agents that are switched on
        rows = [r for r in rows if r[3] in agents]
    by: dict[str, list[tuple]] = collections.defaultdict(list)
    for r in rows:
        by[r[0]].append(r)
    out: dict = {name: summarize(rs) for name, rs in by.items()}
    out["_since"] = since
    out["_counted"] = int(time.time())
    return out
