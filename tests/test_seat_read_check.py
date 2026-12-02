import os
import stat
import tempfile
import unittest
from pathlib import Path

from seat_read_check import SeatReadViolation, check, enforce, repair_dirs


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestSeatReadCheck(unittest.TestCase):
    def test_a_group_readable_file_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "ok.md"
            f.write_text("x")
            os.chmod(f, 0o640)
            self.assertEqual(check([f], root=root), [])

    def test_a_0600_file_fails_and_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "hidden.md"
            f.write_text("x")
            os.chmod(f, 0o600)
            problems = check([f], root=root)
            self.assertTrue(any("hidden.md" in p and "group-readable" in p for p in problems), problems)

    def test_a_readable_file_inside_an_unreadable_dir_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / "closed"
            d.mkdir()
            f = d / "inside.md"
            f.write_text("x")
            os.chmod(f, 0o640)
            os.chmod(d, 0o700)
            problems = check([f], root=root)
            self.assertTrue(any("closed" in p and "ancestor" in p for p in problems), problems)

    def test_enforce_raises_systemexit_with_the_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "bad.md"
            f.write_text("x")
            os.chmod(f, 0o600)
            with self.assertRaises(SeatReadViolation) as raised:
                enforce([f], root=root)
            self.assertIn("bad.md", str(raised.exception))

    def test_repair_dirs_widens_only_narrow_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            narrow = root / "narrow"
            narrow.mkdir()
            os.chmod(narrow, 0o700)
            wide = root / "wide"
            wide.mkdir()
            os.chmod(wide, 0o750)
            repaired = repair_dirs([narrow, wide])
            self.assertEqual(repaired, [narrow])
            self.assertTrue(mode_of(narrow) & 0o010)
            self.assertEqual(mode_of(wide), 0o750)

    def test_a_symlinked_root_is_not_walked_past(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            real.mkdir()
            link = Path(tmp) / "link"
            link.symlink_to(real, target_is_directory=True)
            f = link / "ok.md"
            f.write_text("x")
            os.chmod(f, 0o640)
            self.assertEqual(check([f], root=link), [])

    def test_missing_path_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            problems = check([root / "absent.md"], root=root)
            self.assertTrue(any("absent.md" in p and "unreadable" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
