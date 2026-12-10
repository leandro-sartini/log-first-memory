import os
import unittest
from pathlib import Path

from tests.helpers import TempHome
from tests.test_cli import run_cli
from log_first_memory import db

SRC = Path(__file__).resolve().parent.parent / "src" / "log_first_memory"


class InstructionsTest(TempHome):
    def test_prints_the_block_with_every_command_and_the_pointer_format(self):
        code, out, err = run_cli("instructions")
        self.assertEqual((code, err), (0, ""))
        for needle in ("recall search", "recall read", "recall sql", "recall describe",
                       "recall render", "s:<first 8 chars of session id>#<seq>",
                       "recall rules ..."):
            with self.subTest(needle=needle):
                self.assertIn(needle, out)
        self.assertIn("Never approve, reject, edit or retire", out)

    def test_has_no_vendor_specific_wording(self):
        _, out, _ = run_cli("instructions")
        self.assertNotRegex(out.lower(), r"claude|anthropic|/log-first-memory:|plugin")

    def test_source_file_is_short(self):
        lines = (SRC / "agent_instructions.md").read_text().splitlines()
        self.assertLess(len(lines), 60)

    def test_agent_name_is_noted(self):
        _, out, _ = run_cli("instructions", "--agent", "my-agent")
        self.assertIn("my-agent", out.splitlines()[0])
        _, plain, _ = run_cli("instructions")
        self.assertNotIn("my-agent", plain)

    def test_needs_no_database_and_writes_nothing(self):
        code, _, _ = run_cli("instructions")
        self.assertEqual(code, 0)
        self.assertFalse(Path(self.home, "memory.db").exists())

    def test_claude_skill_keeps_its_own_file(self):
        skill = SRC.parent.parent / "skills" / "log-first-memory" / "SKILL.md"
        self.assertTrue(skill.exists())


class RenderWithoutClaudeTest(TempHome):
    def test_render_prints_the_pinned_block_with_no_claude_environment(self):
        for key in list(os.environ):
            if key.startswith("CLAUDE"):
                self.addCleanup(os.environ.__setitem__, key, os.environ[key])
                del os.environ[key]
        conn = db.connect()
        conn.execute("INSERT INTO cache(kind, scope, text, source_refs, status, created_at) "
                     "VALUES('fact','global','Deploys go to staging-west','[\"s:aaaa0000#1\"]',"
                     "'active','2026-01-01T00:00:00.000Z')")
        conn.commit()
        conn.close()
        code, out, err = run_cli("render")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Deploys go to staging-west", out)
        self.assertTrue(Path(self.home, "hot.md").exists())


if __name__ == "__main__":
    unittest.main()
