#!/usr/bin/env python3
"""The Playnite service of Caddy with two sample libraries: no network, no SSH, no Playnite."""
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
SERVE = ROOT / "linux/.local/bin/caddy-playnite-serve"
if not SERVE.exists():
    SERVE = Path.home() / ".local/bin/caddy-playnite-serve"
sys.dont_write_bytecode = True

STEAM, GOG = "cb91dfc9-b977-43bf-8e70-55f46e410fab", "aebe8b7c-6dc3-4a66-af31-e7375c6b5e9e"
NONE = "00000000-0000-0000-0000-000000000000"
# Stand-ins: a machine is a folder, and it is on while the folder is there. ssh writes down what it was asked.
SFTP = """#!/usr/bin/env python3
import os, pathlib, shlex, shutil, sys
home = pathlib.Path(os.environ["STAND_IN"], sys.argv[-1])
if not home.is_dir(): sys.exit(255)
for line in sys.stdin:
    word, source, target = shlex.split(line)
    source, target = (source, home / target) if word == "put" else (home / source.lstrip("/"), target)
    try: shutil.copy(source, target)
    except OSError:
        if word[0] != "-": sys.exit(1)
"""
SSH = """#!/bin/sh
for last; do :; done
echo "$last" >> "$STAND_IN/ssh.log"
"""


def game(number, name, store=NONE, store_id=None, **more):
    return {"id": "00000000-0000-4000-8000-%012d" % number, "name": name, "store": store, "store_id": store_id,
            "installed": True, "platforms": ["PC (Windows)"], **more}


ONE = [game(1, "Hollow Lantern", STEAM, "100", year=2020, playtime=60, cover="C:\\Users\\me\\[x]\\a.png"),
       game(2, "The Sable Coast™", STEAM, "101", year=2023), game(3, "Rustfall", year=2004),
       game(4, "Moon Garden", year=1994, platforms=["Nintendo SNES"], roms=["D:\\roms\\snes\\garden.sfc"])]
TWO = [game(11, "Hollow Lantern: Final Cut", STEAM, "100", year=2020, playtime=90), game(12, "Sable Coast", GOG, "77", year=2022),
       game(13, "Rustfall", year=2024), game(14, "Moon Garden"), game(15, "Kestrel Down")]


class Playnite(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.addCleanup(self.box.cleanup)
        self.home = Path(self.box.name)
        for name, text in (("sftp", SFTP), ("ssh", SSH)):
            (self.home / "bin").mkdir(exist_ok=True)
            (self.home / "bin" / name).write_text(text)
            (self.home / "bin" / name).chmod(0o755)
        path = os.environ["PATH"]
        self.addCleanup(os.environ.update, PATH=path)
        os.environ.update(PATH="%s:%s" % (self.home / "bin", path), STAND_IN=str(self.home),
                          CADDY_PLAYNITE_STATE=str(self.home / "state"), CADDY_PLAYNITE_SCREENS="desk")
        loader = importlib.machinery.SourceFileLoader("serve", str(SERVE))
        self.serve = importlib.util.module_from_spec(importlib.util.spec_from_loader("serve", loader))
        loader.exec_module(self.serve)
        self.serve.COVERS.mkdir(parents=True)
        self.send("one", ONE, 1)
        self.send("two", TWO, 1)
        for alias in ("one", "two"):
            self.serve.MACHINES[alias] = self.serve.Machine(alias, alias.upper())
            self.serve.MACHINES[alias].look()

    def send(self, alias, games, version, session=None):
        """What the add-on does on a machine."""
        folder = self.home / alias / ".caddy-playnite"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "library.json").write_text(json.dumps({"version": 1, "games": games}))
        (folder / "now.json").write_text(json.dumps({"library": version}))
        if session:
            (folder / "session.json").write_text(json.dumps(session))

    def titles(self):
        return {(title["name"], title["year"]): [copy["machine"] for copy in title["copies"]] for title in self.serve.Shelf.titles}

    def refused(self, *wish):
        with self.assertRaises(self.serve.Refused) as no:
            self.serve.play(*wish)
        return no.exception.status

    def test_one_library(self):
        self.assertEqual(self.titles(), {
            ("Hollow Lantern", 2020): ["one", "two"],      # same store and number, other name
            ("The Sable Coast™", 2023): ["one", "two"],    # other store, a year apart
            ("Rustfall", 2004): ["one"], ("Rustfall", 2024): ["two"],     # a remake
            ("Moon Garden", 1994): ["one"], ("Moon Garden", None): ["two"],     # two platforms
            ("Kestrel Down", None): ["two"]})
        self.assertEqual(self.serve.Shelf.titles[0]["playtime"], 90)
        self.assertEqual([rom for title in self.serve.Shelf.titles for copy in title["copies"] for rom in copy["roms"]],
                         ["D:\\roms\\snes\\garden.sfc"])

    def test_a_machine_that_is_off_keeps_its_titles(self):
        (self.home / "two").rename(self.home / "gone")
        self.serve.MACHINES["two"].look()
        self.assertEqual(self.serve.MACHINES["two"].shown()["state"], "off")
        self.assertIn(("Kestrel Down", None), self.titles())
        self.assertEqual(self.refused("two", TWO[4]["id"], "desk", False), 503)
        self.assertEqual(len(self.serve.Machine("two", "TWO").games), 5)                 # also after a restart
        (self.home / "gone").rename(self.home / "two")
        self.send("two", TWO + [game(16, "New Arrival")], 2)
        self.serve.MACHINES["two"].look()
        self.assertIn(("New Arrival", None), self.titles())

    def test_cover(self):
        picture = self.home / "one/C:/Users/me/[x]/a.png"
        picture.parent.mkdir(parents=True)
        picture.write_bytes(b"\x89PNG picture")
        self.serve.MACHINES["one"].fetch_covers()
        name = next(title["cover"] for title in self.serve.Shelf.titles if title["name"] == "Hollow Lantern")
        self.assertEqual((self.serve.COVERS / name).read_bytes(), b"\x89PNG picture")

    def test_play(self):
        self.assertEqual(self.serve.play("one", ONE[0]["id"], "desk", False), {"screen": "desk"})
        asked = json.loads((self.home / "one/.caddy-playnite/request.json").read_text())
        self.assertEqual(asked["id"], ONE[0]["id"])
        self.assertEqual((self.home / "ssh.log").read_text(), ".local/bin/caddy-moonlight stream ONE 'Playnite via Caddy'\n")
        self.assertEqual(self.refused("one", TWO[0]["id"], "desk", False), 404)          # not in that library
        self.assertEqual(self.refused("one", ONE[0]["id"], "desk; reboot", False), 400)
        self.assertEqual(self.serve.play("one", ONE[0]["id"], "helper", False)["helper"], "moonlight-one")

    def test_another_title_is_open(self):
        self.send("one", ONE, 1, {"id": ONE[1]["id"], "name": "The Sable Coast"})
        self.assertEqual(self.refused("one", ONE[0]["id"], "desk", False), 409)
        self.assertEqual(self.serve.play("one", ONE[1]["id"], "desk", False), {"screen": "desk"})   # back to the open one
        self.serve.play("one", ONE[0]["id"], "desk", True)
        self.assertTrue((self.home / "ssh.log").read_text().endswith("--end-other\n"))

    def test_description(self):
        self.assertEqual(self.serve.text_of("<p>Knight &amp; lamp<br>x</p><script>bad()</script>"), "Knight & lamp\nx")


if __name__ == "__main__":
    unittest.main()
