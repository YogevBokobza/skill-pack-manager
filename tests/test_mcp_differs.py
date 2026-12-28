"""MCP entries that are not what the catalog says: found, shown, updated on request."""
import io
import json
import os
import sqlite3
import tomllib
import unittest

from spm import core, mcp
from spm.core import Model, OpError
from tests.test_core import git
from tests.test_mcp import SECRET, FakeClaude, McpEnv
from tests.test_worktree import WithWorktree

NEW_SECRET = "an0ther-secret-value"
NEW = {"type": "stdio", "command": "node", "args": ["b.js"], "env": {"KEY": NEW_SECRET}}


class Differs(McpEnv):
    def setUp(self):
        super().setUp()
        self.cfg.gemini = True
        self.m = Model(self.cfg)
        self.m.adapters["claude"] = FakeClaude(self.cfg.claude_json, self.cfg.claude_cli)

    def do(self, op, dry=False, **args):
        return self.m.run(op, {"folder": str(self.proj), **args}, dry=dry)

    def catalog(self, name, cfg):
        con = sqlite3.connect(self.cfg.db)
        con.execute("update mcp_servers set server_config=? where name=?", (json.dumps(cfg), name))
        con.commit()
        con.close()

    def server(self, name="alpha-mcp", folder=None):
        v = self.m.folder_view(self.m.load(), str(folder or self.proj))
        return next(m for m in v["mcp"] if m["name"] == name), v

    def test_fresh_entries_never_differ(self):
        self.do("attach", pack="one")
        self.do("attach", pack="web")
        for n in ("alpha-mcp", "web-mcp", "http-mcp"):
            self.assertEqual((self.server(n)[0]["status"], self.server(n)[0]["differs"]), ("ok", {}))

    def test_catalog_change_is_shown_without_values(self):
        self.do("attach", pack="one")
        self.catalog("alpha-mcp", NEW)
        s, v = self.server()
        self.assertEqual(s["status"], "differs")
        self.assertEqual(s["differs"], {c: ["arguments", "environment"] for c in ("claude", "opencode", "codex", "gemini")})
        self.assertTrue(v["in_sync"])  # Sync has nothing to do
        self.assertEqual(self.m.state()["folders"][0]["counts"]["differs"], 1)
        for x in (v, self.m.state(), self.do("mcp_update", dry=True, mcp="alpha-mcp")):
            self.assertNotIn(SECRET, json.dumps(x))
            self.assertNotIn(NEW_SECRET, json.dumps(x))

    def test_sync_leaves_it_and_update_rewrites_it(self):
        self.do("attach", pack="one")
        self.catalog("alpha-mcp", NEW)
        self.do("sync")
        self.assertEqual(self.claude()["alpha-mcp"]["args"], ["a.js"])
        self.do("mcp_update", dry=True, mcp="alpha-mcp")
        self.assertEqual(self.claude()["alpha-mcp"]["args"], ["a.js"])
        res = self.do("mcp_update", mcp="alpha-mcp")
        self.assertEqual((res["errors"], len(res["log"])), ([], 4))
        self.assertEqual(self.claude()["alpha-mcp"], NEW)
        self.assertEqual(self.opencode()["mcp"]["alpha-mcp"]["command"], ["node", "b.js"])
        self.assertEqual(self.codex()["mcp_servers"]["alpha-mcp"]["env"], {"KEY": NEW_SECRET})
        self.assertEqual(self.server()[0]["status"], "ok")

    def test_update_keeps_other_settings_and_servers(self):
        self.do("attach", pack="one")
        f = self.proj / ".codex/config.toml"
        f.write_text('model = "x"\n\n[mcp_servers."alpha-mcp"]\ncommand = "node"\nargs = ["a.js"]\ntool_timeout_sec = 450\n'
                     f'enabled = true\n\n[mcp_servers."alpha-mcp".env]\nKEY = "{SECRET}"\n\n'
                     '[mcp_servers."alpha-mcp".tools.run]\napproval_mode = "approve"\n\n[mcp_servers.mine]\ncommand = "m"\n')
        g = self.proj / ".opencode/opencode.json"
        j = json.loads(g.read_text())
        j["mcp"]["alpha-mcp"]["enabled"] = False
        j["mcp"]["mine"] = {"type": "local", "command": ["m"]}
        g.write_text(json.dumps(j))
        self.assertEqual(self.server()[0]["status"], "ok")  # those settings are not a difference
        self.catalog("alpha-mcp", NEW)
        self.assertEqual(self.do("mcp_update", mcp="alpha-mcp")["errors"], [])
        c = self.codex()
        self.assertEqual(c["mcp_servers"]["alpha-mcp"], {
            "command": "node", "args": ["b.js"], "env": {"KEY": NEW_SECRET}, "tool_timeout_sec": 450, "enabled": True,
            "tools": {"run": {"approval_mode": "approve"}}})
        self.assertEqual((c["model"], c["mcp_servers"]["mine"]), ("x", {"command": "m"}))
        o = self.opencode()["mcp"]
        self.assertEqual((o["alpha-mcp"]["enabled"], o["alpha-mcp"]["command"]), (False, ["node", "b.js"]))
        self.assertEqual(o["mine"], {"type": "local", "command": ["m"]})

    def test_from_a_command_to_a_url(self):
        self.do("attach", pack="one")
        self.catalog("alpha-mcp", {"type": "http", "url": "https://example.test/new"})
        self.do("mcp_update", mcp="alpha-mcp")
        self.assertEqual(self.claude()["alpha-mcp"], {"type": "http", "url": "https://example.test/new"})
        self.assertEqual(self.codex()["mcp_servers"]["alpha-mcp"], {"url": "https://example.test/new"})
        self.assertEqual(self.server()[0]["status"], "ok")

    def test_a_file_tracked_by_git_is_not_updated(self):
        self.do("attach", pack="one")
        f = self.proj / ".opencode/opencode.json"
        before = f.read_text()
        git("add", "-f", ".opencode/opencode.json", cwd=self.proj)
        self.catalog("alpha-mcp", NEW)
        self.do("mcp_update", mcp="alpha-mcp")
        self.assertEqual(f.read_text(), before)
        self.assertEqual(self.claude()["alpha-mcp"], NEW)

    def test_a_failed_claude_update_puts_the_old_entry_back(self):
        self.do("attach", pack="one")
        old = self.claude()["alpha-mcp"]
        self.catalog("alpha-mcp", NEW)
        a, real = self.m.adapters["claude"], self.m.adapters["claude"].run_cli

        def refuse(folder, args):
            if "b.js" in args[-1]:
                raise mcp.McpError("refused")
            real(folder, args)
        a.run_cli = refuse
        self.assertIn("refused", self.do("mcp_update", mcp="alpha-mcp")["errors"][0])
        self.assertEqual(self.claude()["alpha-mcp"], old)

    def test_unknown_server(self):
        with self.assertRaises(OpError):
            self.do("mcp_update", mcp="nope")

    def test_cli_says_so(self):
        from spm.cli import run
        from spm.server import App
        self.do("attach", pack="one")
        self.catalog("alpha-mcp", NEW)
        out = io.StringIO()
        run(["status", str(self.proj)], app=App(self.cfg), out=out)
        self.assertIn("differs from catalog", out.getvalue())

    def test_cli_knows_a_folder_listed_through_a_link(self):
        from spm.cli import run
        from spm.server import App
        link = self.proj.parent / "link"
        core.make_junction(self.proj, link)
        self.m.run("attach", {"pack": "one", "folder": str(link)}, dry=False)
        out = io.StringIO()
        run(["status", str(link)], app=App(self.cfg), out=out)  # the CLI resolves its argument
        self.assertIn("packs: one", out.getvalue())


class Fields(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "both slashes separate folders on Windows only")
    def test_slash_direction_is_not_a_difference(self):
        cfg = {"command": "C:\\n\\node.exe", "args": ["C:\\x.js"], "env": {"D": "D:\\t"}}
        entry = {"command": ["C:/n/node.exe", "C:/x.js"], "environment": {"D": "D:/t"}}
        self.assertEqual(mcp.differs(mcp.OpenCodeFile(), cfg, entry), [])

    def test_sse_is_not_http(self):
        cfg = {"type": "sse", "url": "https://x.test"}
        for a in (mcp.ClaudeLocal, mcp.GeminiFile):
            http = a.spec({"type": "http", "url": "https://x.test"})
            self.assertEqual(mcp.differs(a, cfg, http), ["transport"])

    def test_odd_entries_are_not_judged(self):
        for entry in (None, "x", {"command": 5}, {"command": "a", "env": "b"}):
            self.assertIsInstance(mcp.differs(mcp.OpenCodeFile(), {"command": "a"}, entry), list)
        self.assertEqual(mcp.differs(mcp.OpenCodeFile(), {}, {"command": ["a"]}), [])

    def test_toml_values_survive(self):
        v = {"a": True, "b": 1.5, "c": ["x", 2], "d": {"e f": "g\\h"}}
        text = "".join(f"{mcp.toml_str(k)} = {mcp.toml_value(x)}\n" for k, x in v.items())
        self.assertEqual(tomllib.loads(text), v)


class Worktree(WithWorktree, McpEnv):
    def test_update_reaches_the_worktree(self):
        self.do("attach", pack="one", folder=str(self.proj))
        con = sqlite3.connect(self.cfg.db)
        con.execute("update mcp_servers set server_config=? where name='alpha-mcp'", (json.dumps(NEW),))
        con.commit()
        con.close()
        self.assertEqual(self.view(self.wt)["mcp"][0]["status"], "differs")
        res = self.do("mcp_update", folder=str(self.proj), mcp="alpha-mcp")
        self.assertEqual(sorted(c for c, _ in res["plans"][1]["mcp_update"]), ["codex", "opencode"])  # Claude's list is shared
        self.assertEqual(self.opencode(self.wt)["mcp"]["alpha-mcp"]["command"], ["node", "b.js"])
        self.assertEqual(self.view(self.wt)["mcp"][0]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
