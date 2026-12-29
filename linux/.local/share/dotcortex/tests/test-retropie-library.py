#!/usr/bin/env python3
"""Tests for retropie-library, in a home of their own: no RetroArch, no display, no network."""
import importlib.machinery
import importlib.util
import os
import tempfile
import unittest
import xml.etree.ElementTree as xml
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[3]
LIST = """<?xml version="1.0"?>
<gameList>
	<game><path>./One (U).z64</path><name>One &amp; Only</name><image>~/.emulationstation/downloaded_images/n64/one.png</image>
		<playcount>4</playcount><own>kept</own></game>
	<folder><path>./more</path><name>More</name></folder>
</gameList>
"""


class RetroPieTests(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.home = Path(box.name).resolve()
        before = os.environ["HOME"]
        os.environ["HOME"] = str(self.home)
        self.addCleanup(os.environ.__setitem__, "HOME", before)
        loader = importlib.machinery.SourceFileLoader("retropie_library", str(HERE / "bin/retropie-library"))
        self.program = importlib.util.module_from_spec(importlib.util.spec_from_loader("retropie_library", loader))
        loader.exec_module(self.program)
        self.program.STATE.mkdir(parents=True)
        self.program.SYSTEMS.parent.mkdir()
        self.program.SYSTEMS.write_bytes((HERE.parent / ".emulationstation-config/es_systems.cfg").read_bytes())
        self.games = self.home / "hub/RetroPie/roms/n64"
        (self.games / "more").mkdir(parents=True)
        (self.home / "RetroPie").symlink_to(self.home / "hub/RetroPie")
        for name in ("One (U).z64", "more/Two.n64", "One (U).txt"):
            (self.games / name).write_text("x")
        for name in ("bin/retroarch", "lib/libretro/mupen64plus_next_libretro.so"):
            path = self.program.PROFILE / name
            path.parent.mkdir(parents=True)
            path.write_text("x")
            path.chmod(0o755)

    def system(self):
        return self.program.system_of("n64")

    def refusal(self, *words):
        with self.assertRaises(self.program.Refused) as refused:
            self.program.ready(*words)
        return str(refused.exception)

    def test_a_system_says_why_it_cannot_start_here(self):
        self.assertEqual(self.system().why_not(), "")
        self.assertIn("bsnes-jg_libretro.so is missing", self.program.system_of("snes").why_not())
        self.system().core.unlink()
        self.assertIn("missing", self.refusal("n64", "One (U).z64"))

    def test_only_a_game_of_the_system_starts(self):
        self.assertEqual(self.program.ready("n64", "more/Two.n64")[1].name, "Two.n64")
        for name in ("../n64/One (U).z64", "/etc/passwd", "more//Two.n64", "", "One (U).z64\n"):
            self.assertEqual(self.refusal("n64", name), "That is not the name of a game.")
        self.assertIn("files of that type", self.refusal("n64", "One (U).txt"))
        self.assertIn("not in the folder", self.refusal("n64", "Three.z64"))
        self.assertIn("no system", self.refusal("wii", "x.iso"))

    def test_no_game_without_a_place_for_its_save(self):
        allowed = os.access
        with mock.patch("os.access", lambda path, mode: mode != os.W_OK and allowed(path, mode)):
            self.assertIn("the save would be lost", self.refusal("n64", "One (U).z64"))

    def test_the_command_is_the_one_of_the_system_with_the_shared_settings(self):
        path = self.system().folder / "One (U).z64"
        words = self.program.command(self.system(), path)
        self.assertEqual(words[-3:], ["-L", str(self.system().core), str(path)])
        self.assertEqual(words.count("--appendconfig"), 1)
        self.assertTrue(Path(words[words.index("--config") + 1]).is_file())   # else RetroArch skips the rest
        self.assertIn('system_directory = "%s/RetroPie/BIOS"' % self.home, (self.program.STATE / "paths.cfg").read_text())

    def test_games_come_with_their_list_and_links_are_followed_once(self):
        (self.games / "gamelist.xml").write_text(LIST)
        (self.games / "more/back").symlink_to(self.games)
        one, two = self.program.GameList(self.system()).games()
        self.assertEqual((one["file"], one["name"], one["own"]), ("One (U).z64", "One & Only", "kept"))
        self.assertEqual(one["image"], "%s/RetroPie/stow/.emulationstation/downloaded_images/n64/one.png" % self.home)
        self.assertEqual((two["file"], two["name"]), ("more/Two.n64", "Two"))

    def test_a_played_game_is_counted_and_the_rest_stays(self):
        shared = self.program.STATION / "gamelists/n64/gamelist.xml"
        shared.parent.mkdir(parents=True)
        shared.write_text(LIST)
        self.assertTrue(self.program.note(self.system(), "One (U).z64", self.program.played))
        self.program.favourite("n64", "more/Two.n64", True)
        root = xml.parse(shared).getroot()
        one, two = root.findall("game")
        self.assertEqual((one.findtext("playcount"), one.findtext("own")), ("5", "kept"))
        self.assertRegex(one.findtext("lastplayed"), r"^\d{8}T\d{6}$")
        self.assertEqual((two.findtext("path"), two.findtext("favorite")), ("./more/Two.n64", "true"))
        self.assertEqual(root.findtext("folder/name"), "More")
        self.assertEqual(os.listdir(shared.parent), ["gamelist.xml"])

    def test_no_list_is_made_where_there_is_none(self):
        self.assertFalse(self.program.note(self.system(), "One (U).z64", self.program.played))
        self.assertFalse((self.games / "gamelist.xml").exists())

    def test_the_room_hands_every_game_to_the_host(self):
        out = StringIO()
        with redirect_stdout(out):
            self.program.room_systems()
        entries = xml.fromstring(out.getvalue()).findall("system")
        self.assertEqual(len(entries), len(self.program.systems()))
        self.assertTrue(all(entry.findtext("command").endswith(" play %s %%ROM%%" % entry.findtext("name")) for entry in entries))
        with mock.patch.object(self.program, "ready", side_effect=self.program.Refused("seen")) as ready:
            with self.assertRaises(self.program.Refused):
                self.program.play("n64", "/run/dotcortex/retropie/roms/n64/more/Two.n64")
        ready.assert_called_with("n64", "more/Two.n64")


if __name__ == "__main__":
    unittest.main()
