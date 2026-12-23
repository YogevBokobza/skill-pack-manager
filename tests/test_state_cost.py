"""The state call runs on every refresh: it must not repeat work per folder."""
import json
import unittest
from unittest import mock

from spm import core, insights, mcp
from tests.test_core import Env, git


class StateCost(Env):
    def test_state_skips_the_context_cost_and_the_folder_view_keeps_it(self):
        self.m.run("attach", {"pack": "one", "folder": str(self.proj)}, dry=False)
        with mock.patch.object(insights, "folder_cost", side_effect=AssertionError("not needed here")):
            self.assertTrue(self.m.state()["folders"][0]["in_sync"])
        self.assertGreater(self.m.folder_view(self.m.load(), str(self.proj))["cost"]["claude"]["tokens"], 0)

    def test_one_git_call_answers_for_every_client(self):
        for rel in (".opencode/opencode.json", ".codex/config.toml"):
            (self.proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.proj / ".opencode/opencode.json").write_text(json.dumps({"mcp": {"srv": {}}}))
        (self.proj / ".codex/config.toml").write_text("[mcp_servers.srv]\ncommand = \"x\"\n")
        git("add", ".opencode/opencode.json", cwd=self.proj)
        catalog = mcp.Catalog({"srv": {"config": {"command": "x"}, "global": [], "description": ""}})
        with mock.patch.object(mcp.subprocess, "run", wraps=mcp.subprocess.run) as run:
            have = mcp.actual(self.proj, catalog, self.m.adapters)
        self.assertEqual(have["srv"], {"opencode": "locked", "codex": "managed"})
        self.assertEqual(run.call_count, 1)

    def test_tracked_file_in_a_subfolder_of_the_repository(self):
        sub = self.proj / "client"
        (sub / ".codex").mkdir(parents=True)
        (sub / ".codex/config.toml").write_text("")
        git("add", ".", cwd=self.proj)
        self.assertEqual(mcp.git_tracked(sub, [".codex/config.toml", ".opencode/opencode.json"]), {".codex/config.toml"})
        self.assertEqual(mcp.git_tracked(self.other, [".codex/config.toml"]), set())  # not a repository


if __name__ == "__main__":
    unittest.main()
