"""Changing the path of a folder that was renamed or moved."""
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from spm import core, server
from spm.core import OpError
from tests.test_core import Env, git
from tests.test_mcp import McpEnv


class Move:
    def do(self, op, dry=False, **args):
        return self.m.run(op, args, dry=dry)

    def rename(self) -> Path:
        new = Path(self.tmp.name) / "renamed"
        self.proj.rename(new)
        return new

    def move(self, new, dry=False):
        return self.do("move_folder", dry, folder=str(self.proj), to=str(new))


class Links(Move, Env):
    def test_renamed_folder_keeps_packs_and_extras(self):
        for p in ("one", "two"):
            self.do("attach", pack=p, folder=str(self.proj))
        self.do("extra_add", folder=str(self.proj), skill="delta")
        new = self.rename()
        self.move(new)
        d = self.m.load()
        self.assertEqual([p["paths"] for p in d["packs"].values()], [[str(new)], [str(new)]])
        self.assertEqual(d["folders"], {str(new): {"skills": ["delta"]}})
        self.assertTrue(self.m.folder_view(d, str(new))["in_sync"])
        self.assertFalse(self.proj.exists())
        self.store_intact()

    def test_dry_run_changes_nothing(self):
        self.do("attach", pack="one", folder=str(self.proj))
        before = self.packs.read_text()
        self.assertEqual([p["folder"] for p in self.move(self.other, dry=True)["plans"]], [str(self.other), str(self.proj)])
        self.assertEqual(self.packs.read_text(), before)
        self.assertEqual(self.linked(self.other, "alpha"), [])

    def test_old_folder_that_still_exists_is_cleaned_up(self):
        self.do("attach", pack="one", folder=str(self.proj))
        mine = self.proj / ".claude/skills/mine"
        mine.mkdir()
        (mine / "SKILL.md").write_text("project skill")
        self.move(self.other)
        self.assertEqual(self.linked(self.proj, "alpha"), [])
        self.assertEqual((mine / "SKILL.md").read_text(), "project skill")
        self.assertEqual(len(self.linked(self.other, "alpha")), 3)
        self.store_intact()

    def test_old_path_left_as_a_link_to_the_new_place(self):
        self.do("attach", pack="one", folder=str(self.proj))
        new = self.rename()
        core.make_junction(new, self.proj)
        self.move(new)
        self.assertEqual(len(self.linked(new, "alpha")), 3)

    def test_new_folder_already_in_the_list(self):
        self.do("attach", pack="one", folder=str(self.proj))
        self.do("extra_add", folder=str(self.proj), skill="delta")
        for p in ("one", "two"):
            self.do("attach", pack=p, folder=str(self.other))
        self.do("extra_add", folder=str(self.other), skill="gamma")
        self.assertIn("combined", self.move(self.other, dry=True)["warnings"][0])
        self.move(self.other)
        d = self.m.load()
        self.assertEqual([p["paths"] for p in d["packs"].values()], [[str(self.other)], [str(self.other)]])
        self.assertEqual(set(d["folders"][str(self.other)]["skills"]), {"delta", "gamma"})

    def test_refusals(self):
        with self.assertRaisesRegex(OpError, "not in packs.json"):
            self.move(self.other)
        self.do("attach", pack="one", folder=str(self.proj))
        for to, why in ((self.proj, "already"), (self.proj / "nope", "does not exist"), ("", "full path"), ("x", "full path")):
            with self.assertRaisesRegex(OpError, why):
                self.move(to)


class Mcp(Move, McpEnv):
    def test_servers_follow_the_folder(self):
        self.do("attach", pack="one", folder=str(self.proj))
        self.do("mcp_extra_add", folder=str(self.proj), mcp="http-mcp")
        new = self.rename()
        res = self.move(new)
        self.assertEqual(res["errors"], [])
        self.assertEqual(set(self.claude(new)), {"alpha-mcp", "http-mcp"})
        self.assertTrue(self.m.folder_view(self.m.load(), str(new))["in_sync"])
        # Codex reads the config that moved along only if the new path is trusted
        trusted = tomllib.loads(self.cfg.codex_global.read_text())["projects"]
        self.assertIn(core.norm(new), {core.norm(k) for k in trusted})

    def test_a_config_tracked_by_git_is_not_trusted(self):
        f = self.proj / ".codex/config.toml"
        f.parent.mkdir()
        f.write_text('[mcp_servers."alpha-mcp"]\ncommand = "theirs"\n')
        git("add", "-f", ".codex/config.toml", cwd=self.proj)
        self.do("attach", pack="one", folder=str(self.proj))
        self.move(self.rename())
        self.assertFalse(self.cfg.codex_global.exists())


class Picker(Env):
    @unittest.skipIf(server.MACOS, "macOS uses its own dialog")
    def test_opens_at_the_closest_parent_of_a_missing_folder(self):
        from tkinter import filedialog
        with mock.patch("tkinter.Tk"), mock.patch.object(filedialog, "askdirectory", return_value="") as ask:
            server.pick_folder(str(self.proj / "gone" / "deeper"))
        self.assertEqual(ask.call_args.kwargs["initialdir"], str(self.proj))
