import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "all" / ".local" / "libexec"))
from env_guards.tangle_guard import (TangleDrift, check_sync, check_tangle, declared_ids,
                                     missing_ids)

SRC = """* Config
- id: mcp-recall
- id: mcp-agentify

** Skills index
- id: helmcortex-skills-index
"""

GEN_WITH = """- id: mcp-recall
- id: mcp-agentify
- id: helmcortex-skills-index
"""

GEN_WITHOUT = """- id: mcp-recall
- id: mcp-agentify
"""


class TestDeclared(unittest.TestCase):
    def test_declared_ids_reads_only_id_lines(self):
        self.assertEqual(declared_ids(SRC), {"mcp-recall", "mcp-agentify", "helmcortex-skills-index"})

    def test_a_narrowing_list_limits_the_check(self):
        self.assertEqual(declared_ids(SRC, ["helmcortex-skills-index"]), {"helmcortex-skills-index"})


class TestMissing(unittest.TestCase):
    def test_a_dropped_stanza_is_named(self):
        self.assertEqual(missing_ids(SRC, GEN_WITHOUT), ["helmcortex-skills-index"])

    def test_a_complete_output_reports_nothing(self):
        self.assertEqual(missing_ids(SRC, GEN_WITH), [])

    def test_a_conditional_block_can_be_excluded(self):
        self.assertEqual(missing_ids(SRC, GEN_WITHOUT, unconditional=lambda n: n != "helmcortex-skills-index"), [])

    def test_narrowing_to_one_id_ignores_other_differences(self):
        self.assertEqual(missing_ids(SRC, "- id: mcp-recall\n", ids=["mcp-recall"]), [])


class TestCheckTangle(unittest.TestCase):
    def test_dropping_a_declared_stanza_raises_and_names_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "org.org"; source.write_text(SRC)
            generated = root / "generated.yml"; generated.write_text(GEN_WITHOUT)
            with self.assertRaises(TangleDrift) as raised:
                check_tangle(source, generated)
            self.assertIn("helmcortex-skills-index", str(raised.exception))

    def test_a_faithful_tangle_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "org.org"; source.write_text(SRC)
            generated = root / "generated.yml"; generated.write_text(GEN_WITH)
            check_tangle(source, generated)


class TestCheckSync(unittest.TestCase):
    def test_sync_refuses_a_template_missing_an_entry_the_profile_has(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            template = root / "t.yml"; template.write_text(GEN_WITHOUT)
            profile = root / "p.yml"; profile.write_text(GEN_WITH)
            with self.assertRaises(TangleDrift) as raised:
                check_sync(template, profile)
            self.assertIn("helmcortex-skills-index", str(raised.exception))

    def test_sync_passes_when_the_template_is_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            template = root / "t.yml"; template.write_text(GEN_WITH)
            profile = root / "p.yml"; profile.write_text(GEN_WITH)
            check_sync(template, profile)


if __name__ == "__main__":
    unittest.main()
