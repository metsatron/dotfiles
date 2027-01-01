#!/usr/bin/env python3
"""redstone-neo98-programs against a made-up Windows 98 and Wine prefix. No Windows file is needed."""
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]
TOOL = REPO / "linux/.local/bin/redstone-neo98-programs"


def pe(imports=(), exports=()):
    """A PE file with one section that holds an import and an export table, and nothing else."""
    base, body = 0x1000, bytearray(0x1000)
    at = 0x400

    def put(data):
        nonlocal at
        body[at:at + len(data)] = data
        at += len(data) + (-len(data) % 4)
        return base + at - len(data) - (-len(data) % 4)
    descriptors = b""
    for dll, names in imports:
        thunks = b"".join(struct.pack("<I", put(b"\0\0" + name.encode() + b"\0")) for name in names) + bytes(4)
        table = put(thunks)
        descriptors += struct.pack("<IIIII", table, 0, 0, put(dll.encode() + b"\0"), table)
    import_table = put(descriptors + bytes(20)) if imports else 0
    export_table = 0
    if exports:
        names = put(b"".join(struct.pack("<I", put(name.encode() + b"\0")) for name in exports))
        functions, ordinals = put(struct.pack("<I", base) * len(exports)), put(bytes(2 * len(exports)))
        export_table = put(struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 1, len(exports), len(exports), functions, names, ordinals))
    optional = bytearray(224)
    struct.pack_into("<H", optional, 0, 0x10b)
    struct.pack_into("<IIII", optional, 96, export_table, 40, import_table, 40)
    head = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0" + struct.pack("<HHIIIHH", 0x14c, 1, 0, 0, 0, 224, 0x102)
    section = b".data\0\0\0" + struct.pack("<IIII", 0x1000, base, 0x1000, 0x400) + bytes(16)
    return (head + optional + section).ljust(0x400, b"\0") + bytes(body)


NE = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"NE" + bytes(62)
checks = 0


def check(what, value):
    global checks
    checks += 1
    print(("PASS  " if value else "FAIL  ") + what)
    if not value:
        sys.exit(1)


def write(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


with tempfile.TemporaryDirectory() as temporary:
    data = Path(temporary)
    room = data / "dotcortex/guests/sanctuary-redstone-9x"
    prefix, c = room / "home/.wine-redstone/drive_c", data / "Windows98"
    write(c / "WINDOWS/EXPLORER.EXE")
    (c / "WINDOWS/Start Menu/Programs").mkdir(parents=True)
    (c / "WINDOWS/FONTS").mkdir()
    write(c / "WINDOWS/SYSTEM/USER32.DLL", pe(exports=["MessageBoxA", "RegisterClassW"]))
    write(c / "WINDOWS/SYSTEM/KEEP.DLL", b"Windows 98's own")
    write(c / "WINDOWS/WIN.INI", b"[windows]\r\nload=\r\n[Fonts]\r\nArial=ARIAL.TTF\r\n")
    write(c / "WINDOWS/SYSTEM.INI", b"[mci]\r\ncdaudio=mcicda.drv\r\n")
    write(prefix / "BOWEP/TETRIS.EXE", NE)
    write(prefix / "MSGAMES/win9x/freecell.exe", pe([("USER32.dll", ["MessageBoxA"])]))
    write(prefix / "ENCARTA/ENCART94.EXE", NE)
    shared = b"a shared control"
    write(prefix / "windows/system/THREED.VBX", shared)
    write(room / "wep/expanded/THREED.VBX", shared)
    write(prefix / "windows/system/KEEP.DLL", b"from the pack")
    write(room / "wep/expanded/KEEP.DLL", b"from the pack")
    write(prefix / "windows/system/WINE.DLL", b"Wine's own")
    write(prefix / "windows/ENCARTA.INI", b"[Encarta]\r\nBookPath=F:\\ENCYC94\\\r\n")
    write(prefix / "windows/win.ini", b"[Encarta]\r\nDctFile=F:\\A.DCT\r\n[Fonts]\r\nArial=other\r\nV1 Lucida Sans=V1SP.FON\r\n")
    share = data / "Games"
    env = dict(os.environ, XDG_DATA_HOME=str(data), NEO98_WIN98_ROOT=str(c), DOTCORTEX_ROOT=str(REPO), NEO98_SHARE=str(share))

    def run(*words):
        return subprocess.run([sys.executable, str(TOOL), *words], env=env, capture_output=True, text=True)

    listed = run("list").stdout
    check("a 16-bit program can run", "yes" in next(line for line in listed.splitlines() if "Tetris" in line))
    for name, imports, said in (("NT", [("USER32.dll", ["RegisterClassW"])], "Unicode program for Windows NT"),
                                ("new", [("USER32.dll", ["SetLayered"])], "needs SetLayered in USER32.DLL"),
                                ("missing", [("DWMAPI.dll", ["X"])], "needs DWMAPI.DLL")):
        write(prefix / "MSGAMES/win9x/freecell.exe", pe(imports))
        check("a program that cannot run is named as such: " + name, said in run("list").stdout)
    write(prefix / "MSGAMES/win9x/freecell.exe", pe([("USER32.dll", ["MessageBoxA"])]))

    done = run("link")
    check("link succeeds: " + done.stderr.strip(), done.returncode == 0)
    check("BOWEP is the prefix's folder", (c / "BOWEP").is_symlink() and (c / "BOWEP/TETRIS.EXE").read_bytes() == NE)
    check("a shared file is copied", (c / "WINDOWS/SYSTEM/THREED.VBX").read_bytes() == shared)
    check("Windows 98's own file stays", (c / "WINDOWS/SYSTEM/KEEP.DLL").read_bytes() == b"Windows 98's own")
    check("Wine's own file is not copied", not (c / "WINDOWS/SYSTEM/WINE.DLL").exists())
    check("Encarta's disc is D:", b"BookPath=D:\\ENCYC94\\" in (c / "WINDOWS/ENCARTA.INI").read_bytes())
    ini = (c / "WINDOWS/WIN.INI").read_bytes()
    check("WIN.INI: new keys in, old ones kept", all(one in ini for one in (b"DctFile=D:\\A.DCT", b"V1 Lucida Sans=", b"Arial=ARIAL.TTF", b"load=")) and b"other" not in ini)
    top = c / "WINDOWS/Start Menu/Programs/Redstone 9X"
    links = [path for path in top.rglob("*.lnk")]
    tetris = next(path for path in links if "etris" in path.name)
    check("Tetris is in the Start menu", b"C:\\BOWEP\\TETRIS.EXE\0" in tetris.read_bytes())
    before = {path: path.read_bytes() for path in c.rglob("*") if path.is_file()}
    run("link")
    check("a second link changes nothing", before == {path: path.read_bytes() for path in c.rglob("*") if path.is_file()})

    games = run("games").stdout.splitlines()
    check("50 games are listed", len(games) == 50 and all("not installed" in line for line in games))
    missing = run("game", "starcraft")
    check("a missing game says where to put it", missing.returncode == 1 and "starcraft.iso" in missing.stderr)
    write(data / "dotcortex/guests/sanctuary-redstone-neo98/media/games/starcraft.iso")
    disc = run("game", "starcraft")
    check("with its disc, Windows opens to install it", disc.returncode == 3 and disc.stdout.strip().endswith("starcraft.iso"))
    write(c / "Program Files/StarCraft/StarCraft.exe", NE)
    write(c / "GAMES/quake2/quake2.exe", NE)
    write(c / "GAMES/revolt/rvgl.exe", NE)
    write(c / "GAMES/revolt/SETUP.EXE", NE)
    write(c / "Program Files/Accessories/pinball.exe", NE)
    found = run("game", "starcraft")
    check("an installed game is found", found.returncode == 0 and found.stdout.splitlines()[1].endswith("\\Redstone 9X\\Games\\StarCraft.lnk"))
    run("game", "quake2")
    check("arguments are in the shortcut", "+set gl_driver opengl32".encode() in (top / "Games/Quake II.lnk").read_bytes())
    check("a program of another name is found in the game's own folder", run("game", "revolt").returncode == 0)
    check("another program of the same name is not taken", run("game", "pinball").returncode == 1)

    for path in ("Unreal Tournament/System/UnrealTournament.exe", "lutris/half-life/drive_c/SIERRA/Half-Life/hl.exe",
                 "Age of Empires II/EMPIRES2.EXE", "Age of Empires/empires.exe", "starcraft/StarCraft.exe",
                 "space/drive_c/Program Files/Windows NT/Pinball/PINBALL.EXE", "old/windows/quake/WINQUAKE.EXE",
                 "Forsaken/ProjectX.exe", "Forsaken/setup.exe", "Diablo II/Game.exe", "discs/Diablo II.iso", "discs/Diablo.iso", "discs/Quake III Arena.iso", "discs/Quake II.iso"):
        write(share / path, NE)
    said = run("share")
    links = {path.name: os.readlink(path) for path in (c / "GAMES").iterdir() if path.is_symlink()}
    room_share = "/run/dotcortex/games/"
    check("the share's games run from the share: " + said.stderr.strip(), links == {
        "forsaken": room_share + "Forsaken", "ut": room_share + "Unreal Tournament", "uplink": room_share + "lutris/half-life/drive_c/SIERRA/Half-Life",
        "aoe": room_share + "Age of Empires", "aoe2": room_share + "Age of Empires II"})
    discs = {path.name: os.readlink(path) for path in (data / "dotcortex/guests/sanctuary-redstone-neo98/media/games").iterdir() if path.is_symlink()}
    check("a disc goes to its own part of a series", discs == {
        "diablo.iso": room_share + "discs/Diablo.iso", "quake3.iso": room_share + "discs/Quake III Arena.iso"})
    found = run("game", "ut")
    check("a game of the share starts by its path there: " + found.stderr.strip(), found.returncode == 0
          and b"C:\\GAMES\\ut\\System\\UnrealTournament.exe\0" in (top / "Games/Unreal Tournament.lnk").read_bytes())
    share.rename(data / "gone")
    listed = run("games").stdout
    check("without the share the list still stands", "Unreal Tournament \u2014 Neo98 game\n" in listed)
    check("and the game says the share is missing", "does not reach" in run("game", "ut").stderr)
    check("and sharing again changes nothing", "stay as they were" in run("share").stdout and (c / "GAMES/ut").is_symlink())
    (data / "gone").rename(share)

    lock = open(str(c.resolve()) + ".host-lock", "a")
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_EX)
    check("link refuses while Windows runs", "running" in run("link").stderr)
    lock.close()
    run("unlink")
    check("unlink leaves the prefix alone", not (c / "BOWEP").exists() and (prefix / "BOWEP/TETRIS.EXE").exists() and not top.exists())
    check("and the share", not (c / "GAMES/ut").is_symlink() and (share / "Unreal Tournament/System/UnrealTournament.exe").exists())
print("%d checks passed" % checks)
