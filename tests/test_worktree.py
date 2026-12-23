"""Git worktrees get what their main checkout gets, and never damage it."""
import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from spm import core, osinfo, worktree
from tests.test_core import Env, git
from tests.test_insights import jsonl
from tests.test_mcp import McpEnv


def commit(repo: Path):
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x", cwd=repo)


def status(folder: Path) -> str:
    return subprocess.run(["git", "status", "--porcelain"], cwd=folder, capture_output=True, text=True).stdout.strip()


class WithWorktree:
    def setUp(self):
        super().setUp()
        commit(self.proj)
        self.wt = Path(self.tmp.name) / "wt"
        git("worktree", "add", "-q", "--detach", str(self.wt), cwd=self.proj)

    def do(self, op, dry=False, **args):
        return self.m.run(op, args, dry=dry)

    def view(self, folder):
        return self.m.folder_view(self.m.load(), str(folder))


class Find(WithWorktree, Env):
    def same(self, a, b):
        self.assertEqual(core.real(a), core.real(b))

    def test_both_directions(self):
        self.same(worktree.main_of(self.wt), self.proj)
        self.assertIsNone(worktree.main_of(self.proj))
        self.assertIsNone(worktree.main_of(self.other))
        self.same(worktree.linked(self.proj)[0], self.wt)
        self.assertEqual(worktree.linked(self.wt), [])
        self.same(worktree.others(self.wt)[0], self.proj)
        self.same(worktree.others(self.proj)[0], self.wt)

    def test_relative_paths_in_git_files(self):
        entry = self.proj / ".git/worktrees/wt"
        (self.wt / ".git").unlink()  # hidden on Windows, which refuses to overwrite it
        (self.wt / ".git").write_text(f"gitdir: {os.path.relpath(entry, self.wt)}\n")
        (entry / "gitdir").write_text(os.path.relpath(self.wt / ".git", entry) + "\n")
        self.same(worktree.main_of(self.wt), self.proj)
        self.same(worktree.linked(self.proj)[0], self.wt)

    def test_a_git_file_that_only_claims_to_be_a_worktree(self):
        (self.other / ".git").write_text((self.wt / ".git").read_text())
        self.assertIsNone(worktree.main_of(self.other))

    def test_submodule_and_deleted_worktree(self):
        (self.proj / ".git/modules/sub").mkdir(parents=True)
        (self.other / ".git").write_text(f"gitdir: {self.proj / '.git/modules/sub'}\n")
        self.assertIsNone(worktree.main_of(self.other))
        (self.wt / ".git").unlink()
        self.assertEqual(worktree.linked(self.proj), [])


class Inherit(WithWorktree, Env):
    def test_attach_and_detach_reach_the_worktree(self):
        pre = self.do("attach", dry=True, pack="one", folder=str(self.proj))
        self.assertEqual(len(pre["plans"]), 2)
        self.assertEqual(self.linked(self.wt, "alpha"), [])
        self.do("attach", pack="one", folder=str(self.proj))
        self.assertEqual(len(self.linked(self.wt, "alpha")), 3)
        self.assertEqual((status(self.proj), status(self.wt)), ("", ""))
        self.assertEqual(self.m.load()["packs"]["one"]["paths"], [str(self.proj)])  # no entry of its own
        self.do("detach", pack="one", folder=str(self.proj))
        self.assertEqual(self.linked(self.wt, "alpha"), [])
        self.assertNotIn("alpha", self.excludes())
        self.store_intact()

    def test_new_worktree_is_reported_and_synced(self):
        self.do("attach", pack="one", folder=str(self.proj))
        wt2 = Path(self.tmp.name) / "wt2"
        git("worktree", "add", "-q", "--detach", str(wt2), cwd=self.proj)
        row = self.m.state()["folders"][0]
        self.assertTrue(row["in_sync"])
        self.assertEqual({Path(w["folder"]).name: w["in_sync"] for w in row["worktrees"]}, {"wt": True, "wt2": False})
        v = self.view(wt2)
        self.assertEqual((v["packs"], v["inherited"], v["via"]), ([], ["one"], []))
        self.do("sync", folder=str(self.proj))
        self.assertTrue(all(w["in_sync"] for w in self.m.state()["folders"][0]["worktrees"]))

    def test_own_extra_of_a_worktree_stays_there(self):
        self.do("attach", pack="one", folder=str(self.proj))
        self.do("extra_add", skill="alpha", folder=str(self.wt))
        self.do("extra_add", skill="delta", folder=str(self.wt))
        self.assertEqual(self.linked(self.proj, "delta"), [])
        self.assertEqual(self.view(self.wt)["extras"], ["alpha", "delta"])
        self.do("extra_remove", skill="delta", folder=str(self.wt))
        self.assertEqual(self.linked(self.wt, "delta"), [])
        # removing it keeps the pack's copy
        self.do("extra_remove", skill="alpha", folder=str(self.wt))
        self.assertEqual(len(self.linked(self.wt, "alpha")), 3)

    def test_shared_exclude_line_stays_while_a_checkout_needs_it(self):
        self.do("attach", pack="one", folder=str(self.wt))
        self.do("attach", pack="one", folder=str(self.proj))
        self.do("detach", pack="one", folder=str(self.proj))  # the worktree has its own attachment
        self.assertEqual(self.linked(self.proj, "alpha"), [])
        self.assertEqual(len(self.linked(self.wt, "alpha")), 3)
        self.assertEqual(status(self.wt), "")

    def test_folders_attached_through_another_spelling(self):
        # git knows the real paths; packs.json holds them through a link
        alias = Path(self.tmp.name) / "alias"
        osinfo.make_junction(Path(self.tmp.name), alias)
        self.do("attach", pack="one", folder=str(alias / "proj"))
        self.assertEqual(self.view(self.wt)["inherited"], ["one"])
        self.do("attach", pack="two", folder=str(alias / "wt"))
        self.do("detach", pack="one", folder=str(alias / "proj"))
        self.assertEqual(self.linked(self.wt, "alpha"), [])
        self.assertEqual(len(self.linked(self.wt, "gamma")), 3)
        osinfo.unlink_link(alias)

    def test_removing_the_worktree_keeps_the_store(self):
        self.do("attach", pack="one", folder=str(self.proj))
        git("worktree", "remove", str(self.wt), cwd=self.proj)
        self.store_intact()
        self.assertEqual(worktree.linked(self.proj), [])

    def test_junction_when_windows_refuses_symlinks(self):
        with mock.patch.object(osinfo, "WINDOWS", True), \
                mock.patch.object(osinfo.os, "symlink", side_effect=OSError(1314, "privilege")), \
                mock.patch.object(osinfo, "make_junction") as junction:
            osinfo.make_worktree_link(self.store / "alpha", self.wt / "x")
        junction.assert_called_once()

    def test_scan_shows_the_inherited_pack(self):
        self.do("attach", pack="one", folder=str(self.proj))
        found = {Path(p["folder"]).name: p for p in self.m.scan()}
        self.assertEqual(found["wt"]["packs"], ["one"])

    def test_use_in_a_worktree_counts_for_the_project(self):
        sub = self.wt / "src"
        sub.mkdir()
        jsonl(self.home / ".claude/projects/p/s.jsonl", [
            {"cwd": str(sub), "timestamp": "2026-03-01T00:00:00Z", "name": "Skill", "input": {"skill": "alpha"}}])
        folder = self.m.usage()["alpha"]["folders"][0][0]
        self.assertEqual(core.real(folder), core.real(self.proj))

    def test_cli_status(self):
        from spm.cli import run
        from spm.server import App
        self.do("attach", pack="one", folder=str(self.proj))
        out = io.StringIO()
        run(["status"], app=App(self.cfg), out=out)
        self.assertIn("1 worktree, in sync", out.getvalue())
        out = io.StringIO()
        run(["status", str(self.wt)], app=App(self.cfg), out=out)
        self.assertIn("from there: one", out.getvalue())


class Mcp(WithWorktree, McpEnv):
    def test_files_are_per_worktree_and_claude_is_shared(self):
        res = self.do("attach", pack="one", folder=str(self.proj))
        self.assertEqual(sorted(res["plans"][1]["mcp_add"]), [["codex", "alpha-mcp"], ["opencode", "alpha-mcp"]])
        self.assertIn("alpha-mcp", self.opencode(self.wt)["mcp"])
        self.assertIn("alpha-mcp", self.claude(self.wt))
        self.assertEqual({m["name"]: m["status"] for m in self.view(self.wt)["mcp"]}, {"alpha-mcp": "ok"})
        projects = json.loads(self.cfg.claude_json.read_text())["projects"]
        self.assertEqual([core.real(p) for p in projects], [core.real(self.proj)])
        self.assertEqual((status(self.proj), status(self.wt)), ("", ""))

    def test_worktree_never_removes_a_server_of_the_main_checkout(self):
        cli = self.m.adapters["claude"]
        cli.run_cli(self.proj, ["mcp", "add-json", "--scope", "local", "http-mcp", '{"url":"https://example.test"}'])
        res = self.do("sync", folder=str(self.wt))
        self.assertEqual(res["plans"][0]["mcp_remove"], [])
        self.assertIn("http-mcp", self.claude())

    def test_main_checkout_keeps_what_a_worktree_wants(self):
        self.do("attach", pack="one", folder=str(self.wt))
        self.m.adapters["claude"].run_cli(self.proj, ["mcp", "add-json", "--scope", "local", "alpha-mcp", '{"command":"node"}'])
        self.assertEqual(self.do("sync", folder=str(self.proj))["plans"][0]["mcp_remove"], [])
        self.do("detach", pack="one", folder=str(self.wt))
        self.do("sync", folder=str(self.proj))
        self.assertNotIn("alpha-mcp", self.claude())

    def test_detach_from_the_main_checkout_removes_it_everywhere(self):
        self.do("attach", pack="one", folder=str(self.proj))
        self.do("detach", pack="one", folder=str(self.proj))
        self.assertEqual((self.claude(), self.opencode(self.wt)), ({}, {}))


if __name__ == "__main__":
    unittest.main()
