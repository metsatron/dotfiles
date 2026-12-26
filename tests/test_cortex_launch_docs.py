"""Point 6: the Caddy request page is documentation only and names the contract."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cortex_launch_testlib as tl  # noqa: E402

DOC = tl.ROOT / "docs/cortex-launch-caddy.md"


class CaddyDesignPage(unittest.TestCase):
    def setUp(self):
        self.assertTrue(DOC.is_file(), "docs/cortex-launch-caddy.md is missing")
        self.text = DOC.read_text()

    def test_it_documents_the_id_and_target_only_request(self):
        self.assertIn('"id"', self.text)
        self.assertIn('"target"', self.text)
        self.assertIn("exactly two fields and nothing else", self.text)
        self.assertIn("No command, executable, argument list, shell string", self.text)
        self.assertIn("cortex-launch run", self.text)
        self.assertIn("only the action id", self.text)

    def test_it_documents_the_protections(self):
        for phrase in (
            "Authenticated operator only",
            "Origin, CSRF and replay controls",
            "Revalidate at every boundary",
            "Confirmation stays explicit",
            "Narrow execution surface",
            "never falls back to another machine",
        ):
            self.assertIn(phrase, self.text)

    def test_it_documents_what_must_be_decided_and_that_no_service_exists_here(self):
        self.assertIn("What must be decided", self.text)
        self.assertIn("No web service, Caddy route, browser handler or keybinding is implemented here", self.text)
        self.assertIn("default-deny grant", self.text)
        self.assertIn("headless target", self.text)
        self.assertIn("free launcher key", self.text)


if __name__ == "__main__":
    unittest.main()
