#!/usr/bin/env python3
"""Tests for lutris-library, in a home of their own: no Lutris, no display, no network."""
import importlib.machinery
import importlib.util
import os
import sqlite3
import tempfile
import tomllib
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

PROGRAM = Path(__file__).resolve().parents[3] / "bin/lutris-library"


class LutrisTests(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.home = Path(box.name).resolve()
        before = os.environ["HOME"]
        os.environ["HOME"] = str(self.home)
        self.addCleanup(os.environ.__setitem__, "HOME", before)
        loader = importlib.machinery.SourceFileLoader("library", str(PROGRAM))
        self.program = importlib.util.module_from_spec(importlib.util.spec_from_loader("library", loader))
        loader.exec_module(self.program)
        self.games = self.home / ".config/lutris/games"
        self.games.mkdir(parents=True)
        (self.home / ".local/share/lutris").mkdir(parents=True)
        (self.home / "hub/RetroPie").mkdir(parents=True)
        (self.home / "RetroPie").symlink_to(self.home / "hub/RetroPie")
        self.db = sqlite3.connect(self.home / ".local/share/lutris/pga.db")
        self.addCleanup(self.db.close)
        self.db.executescript(
            "CREATE TABLE games (id INTEGER PRIMARY KEY, name, sortname, slug, runner, platform, directory, installed, year,"
            " configpath, lastplayed, playtime, service, service_id);"
            "CREATE TABLE categories (id INTEGER PRIMARY KEY, name); CREATE TABLE games_categories (game_id, category_id);")

    def game(self, name, runner="wine", config="", directory="", installed=1):
        cursor = self.db.execute("INSERT INTO games (name, slug, runner, directory, installed, configpath)"
                                 " VALUES (?, ?, ?, ?, ?, ?)", (name, name.lower(), runner, directory, installed, name))
        self.db.commit()
        (self.games / (name + ".yml")).write_text(config)
        return cursor.lastrowid

    def file(self, path):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
        return path

    def why(self, name):
        game = next(game for game in self.program.library() if game["name"] == name)
        return self.program.Windows().start(game)[1]

    def test_the_library_leaves_out_hidden_and_removed_games(self):
        self.game("beta")
        self.game("Alpha")
        self.game("gone", installed=0)
        hidden = self.game("secret")
        self.db.execute("INSERT INTO categories VALUES (7, '.hidden')")
        self.db.execute("INSERT INTO games_categories VALUES (?, 7)", (hidden,))
        self.db.commit()
        games = self.program.listing(True)["titles"]
        self.assertEqual([game["title"] for game in games], ["Alpha", "beta"])
        self.assertFalse(games[0]["windows"]["ok"])

    def test_a_title_has_the_names_that_caddys_lists_share(self):
        self.game("The Alpha", "linux")
        self.db.execute("UPDATE games SET playtime = 1.5, lastplayed = 1798000000, platform = 'Linux', slug = 'alpha',"
                        " service = 'gog', service_id = 77")
        self.db.execute("INSERT INTO categories VALUES (1, 'favorite'), (2, 'Arena')")
        self.db.execute("INSERT INTO games_categories VALUES (1, 1), (1, 2)")
        self.db.commit()
        picture = self.file(".local/share/lutris/coverart/alpha.jpg")
        self.program.running = lambda: ["The Alpha"]
        answer = self.program.listing()
        host, title = answer["machines"][0]["name"], answer["titles"][0]
        self.assertEqual(answer["machines"][0]["running"], {"id": "1", "name": "The Alpha"})
        self.assertGreater(answer["as_of"], 1798000000)
        cover = title.pop("cover")
        self.assertEqual(title, {
            "id": "1", "title": "The Alpha", "system": "PC (Linux)", "state": "playing",
            "ways": [{"id": "1", "title": "Lutris", "machine": host, "backend": "lutris", "kind": "linux",
                      "launcher": "Lutris"}],
            "machines": [{"name": host, "id": "1", "installed": True, "library": "GOG", "store_id": "77",
                          "played": 1798000000, "playtime": 5400}],
            "sort": "alpha", "platforms": ["PC (Linux)"], "categories": ["Arena"], "favorite": True,
            "libraries": ["GOG"], "played": 1798000000, "playtime": 5400})
        self.assertEqual(self.program.listing()["version"], answer["version"])
        os.utime(picture, (1, 1))
        self.assertNotEqual(self.program.listing()["titles"][0]["cover"], cover)
        self.assertNotEqual(self.program.listing()["version"], answer["version"])

    def test_what_is_empty_is_left_out(self):
        self.game("Beta", "vice")
        title = self.program.listing()["titles"][0]
        self.assertEqual(set(title), {"id", "title", "system", "cover", "state", "ways", "machines", "sort", "platforms"})
        self.assertIsNone(title["cover"])
        self.assertEqual(self.program.system({"platform": "Amiga 1200", "runner": "fsuae"}), "Commodore Amiga")

    def test_a_game_in_the_shared_folder_gets_an_entry(self):
        self.file("RetroPie/pfx/drive_c/Old Game/Game.EXE")
        self.file("RetroPie/pfx/drive_c/users/me/AppData/Roaming/Microsoft/x")
        base = "%s/RetroPie/pfx" % self.home
        number = self.game("old", config="game:\n  exe: %s/drive_c/old game/game.exe\n  prefix: %s\n"
                           "  args: -w 5 -data \"%s/drive_c\"\n" % (base, base, str(self.home) + "/hub/RetroPie/pfx"))
        out = StringIO()
        with redirect_stdout(out):
            self.program.windows_list()
        self.assertEqual(tomllib.loads(out.getvalue())["game"], [{
            "id": "lutris-%d" % number, "name": "old",
            "windows": {"program": "{share}/pfx/drive_c/old game/game.exe", "args": ["-w", "5", "-data", "{share}/pfx/drive_c"]}}])

    def test_why_not(self):
        exe = self.file("RetroPie/pfx/drive_c/g.exe")
        self.file("RetroPie/pfx/drive_c/users/steamuser/Saved Games/Studio/1.sav")
        self.file("Games/p/drive_c/g.exe")
        self.game("saves", config="game: {exe: %s}" % exe)
        self.game("elsewhere", config="game: {exe: drive_c/g.exe}", directory="%s/Games/p" % self.home)
        self.game("broken", config="game: [")
        self.game("native", "linux")
        self.game("rom", "libretro")
        self.assertIn("Saved Games/Studio", self.why("saves"))
        self.assertIn("outside the shared", self.why("elsewhere"))
        self.assertIn("could not be read", self.why("broken"))
        self.assertIn("Linux program", self.why("native"))
        self.assertIn("Windows copy of libretro", self.why("rom"))
        self.file(".local/state/lutris-sync/games-share").write_text("//MACHINE/Games\n")
        self.assertEqual(self.why("elsewhere"), "")

    def test_nothing_starts_without_someone_at_the_desk(self):
        self.program.SESSION = set()
        self.assertIn("Nobody is logged in", self.program.start()["error"])


if __name__ == "__main__":
    unittest.main()
