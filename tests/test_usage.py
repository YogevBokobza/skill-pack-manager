"""Usage counts from OpenCode's three storage layouts and from Claude Code logs
of sessions that OpenCode ran."""
import json
import sqlite3
import unittest

from spm import usage
from tests.test_core import Env
from tests.test_insights import jsonl

MS = 1767225600000  # 2026-01-01
DAY = 86_400_000
NAMES = {"alpha", "beta", "gamma", "delta"}


def dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def tool(cid, name, **inp):
    return {"type": "tool", "id": cid, "name": name, "state": {"status": "completed", "input": inp}}


class OpenCode(Env):
    def setUp(self):
        super().setUp()
        self.db = self.home / ".local/share/opencode/opencode.db"
        self.db.parent.mkdir(parents=True)

    def sql(self, statement, *args):
        con = sqlite3.connect(self.db)
        con.execute(statement, args)
        con.commit()
        con.close()

    def old_layout(self, cid):
        self.sql("create table session (id text, directory text, time_created integer)")
        self.sql("create table part (id text, session_id text, time_created integer, data text)")
        self.sql("insert into session values ('s', '/old', ?)", MS)
        self.sql("insert into part values ('p', 's', ?, ?)", MS, dumps(
            {"type": "tool", "tool": "skill", "callID": cid, "state": {"input": {"name": "alpha"}}}))

    def new_layout(self):
        self.sql("create table session_v2 (id text, directory text, time_created integer)")
        self.sql("create table session_message (session_id text, type text, time_created integer, data text)")
        self.sql("create table session_part (session_id text, type text, time_created integer, data text)")
        self.sql("insert into session_v2 values ('s', '/new', ?)", MS)

    def message(self, *blocks):
        self.sql("insert into session_message values ('s', 'assistant', ?, ?)", MS, dumps({"content": blocks}))

    def part(self, block, day=0, session="s"):
        self.sql("insert into session_part values (?, 'tool', ?, ?)", session, MS + day * DAY, dumps(block))

    def claude_log(self, *blocks):
        jsonl(self.home / ".claude/projects/p/s.jsonl", [
            {"cwd": "/w", "timestamp": "2026-01-05T00:00:00Z", "type": "assistant",
             "message": {"content": [{"type": "tool_use", **b}]}} for b in blocks])

    def rows(self):
        return sorted(usage.events(NAMES, self.home)[0])

    def test_a_call_copied_to_the_new_table_counts_once(self):
        self.old_layout("c1")
        self.new_layout()
        self.message(tool("c1", "skill", id="alpha"), tool("c2", "skill", id="beta"))
        self.assertEqual([r[0] for r in self.rows()], ["alpha", "beta"])

    def test_calls_in_session_part_count(self):
        self.new_layout()
        self.part(tool("c3", "skill", id="gamma"), day=1)
        self.part(tool("c4", "read", path="/r/using-web/references/delta/delta.md"), day=2)
        self.part(tool("c5", "shell", command='grep "skill" references'))
        self.assertEqual(self.rows(), [("delta", "2026-01-03", "/new", "opencode", "router"),
                                       ("gamma", "2026-01-02", "/new", "opencode", "call")])

    def test_same_call_id_in_two_sessions_is_two_calls(self):
        # some providers number their calls from zero in every session
        self.new_layout()
        self.sql("insert into session_v2 values ('t', '/t', ?)", MS)
        self.part(tool("call_0", "skill", id="alpha"))
        self.part(tool("call_0", "skill", id="alpha"), session="t")
        self.assertEqual([r[2] for r in self.rows()], ["/new", "/t"])

    def test_odd_rows_are_skipped(self):
        self.new_layout()
        self.message(None, "skill", {"type": "tool", "id": "x", "name": "skill", "state": None})
        self.sql("insert into session_part values ('s', 'tool', ?, 'not json \"skill\"')", MS)
        self.part(tool("c6", "skill", id=5))
        self.part(tool("c7", "skill", id="alpha"))
        self.assertEqual([r[0] for r in self.rows()], ["alpha"])

    def test_bridged_call_in_both_places_counts_once(self):
        self.new_layout()
        self.part(tool("toolu_1", "skill", id="alpha"))
        self.claude_log({"id": "toolu_1", "name": "mcp__opencode__skill", "input": {"id": "alpha"}},
                        {"id": "toolu_2", "name": "mcp__opencode__skill", "input": {"id": "beta"}},
                        {"id": "toolu_3", "name": "Skill", "input": {"skill": "gamma"}})
        self.assertEqual([(r[0], r[2], r[3]) for r in self.rows()],
                         [("alpha", "/new", "opencode"), ("beta", "/w", "opencode"), ("gamma", "/w", "claude")])

    def test_bridged_router_read(self):
        self.claude_log({"id": "t", "name": "mcp__opencode__read",
                         "input": {"path": r"D:\r\using-web\references\alpha\alpha.md"}})
        self.assertEqual(self.rows(), [("alpha", "2026-01-05", "/w", "opencode", "router")])


if __name__ == "__main__":
    unittest.main()
