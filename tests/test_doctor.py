import contextlib
import io
import json
import os
import shlex
import stat
from pathlib import Path
from unittest import mock

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import cli, db, doctor, paths

REPO = Path(__file__).resolve().parent.parent
FTS5_MESSAGE = ("This Python's SQLite has no FTS5 support; log-first-memory needs it. "
                "Try a python.org or Homebrew Python.")


def init_quietly():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = doctor.init()
    return code, out.getvalue()


class DoctorTest(TempHome):
    def results(self):
        return {name: (ok, msg) for name, ok, msg in doctor.check()}

    def test_init_without_fts5(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(db, "FTS5_AVAILABLE", return_value=False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = doctor.init()
        self.assertNotEqual(code, 0)
        self.assertIn(FTS5_MESSAGE, out.getvalue() + err.getvalue())
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())
        self.assertFalse(paths.db_path().exists())

    def test_init_creates_everything_and_is_repeatable(self):
        generate.write_corpus(Path(self.claude_dir))
        code, out = init_quietly()
        self.assertEqual(code, 0)
        self.assertIn("sessions", out)
        self.assertTrue(paths.hot_path().exists())
        conn = db.connect()
        installed = db.get_meta(conn, "installed_at")
        through = db.get_meta(conn, "dreamed_through")
        events = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        conn.close()
        self.assertTrue(installed and through)
        self.assertGreater(events, 0)
        code, out = init_quietly()
        self.assertEqual(code, 0)
        conn = db.connect()
        self.assertEqual(db.get_meta(conn, "installed_at"), installed)
        self.assertEqual(db.get_meta(conn, "dreamed_through"), through)
        self.assertEqual(conn.execute("SELECT count(*) FROM events").fetchone()[0], events)
        conn.close()

    def test_init_progress_every_50_files(self):
        proj = Path(self.claude_dir) / "projects" / "p"
        proj.mkdir(parents=True)
        for i in range(101):
            (proj / f"{i:04d}.jsonl").write_text("", encoding="utf-8")
        code, out = init_quietly()
        self.assertEqual(code, 0)
        self.assertEqual(out.count("progress:"), 2)

    def test_doctor_reports(self):
        generate.write_corpus(Path(self.claude_dir))
        init_quietly()
        results = self.results()
        for name in ("python", "fts5", "permissions", "transcripts", "database"):
            with self.subTest(name=name):
                self.assertTrue(results[name][0], results[name])
        self.assertIn("transcripts", results["transcripts"][1])
        self.assertIn("30", results["retention"][1])
        self.assertTrue(results["retention"][0])
        self.assertTrue(results["dreamer"][0])  # a warning, never a failure
        self.assertTrue(results["sources"][0], results["sources"])

    def test_no_claude_code_directory_is_a_warning_and_has_no_retention_line(self):
        init_quietly()
        results = self.results()
        ok, msg = results["transcripts"]
        self.assertTrue(ok)
        self.assertIn("Claude Code transcripts were not found", msg)
        self.assertIn("other sources still work", msg)
        self.assertNotIn("retention", results)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor.report()
        self.assertRegex(out.getvalue(), r"(?m)^warn transcripts: ")
        self.assertNotIn("FAIL transcripts", out.getvalue())

    def test_doctor_reports_overridden_transcripts_dir(self):
        other = Path(self._tmp) / "other"
        generate.write_corpus(other)
        os.environ["LOG_FIRST_MEMORY_TRANSCRIPTS"] = str(other / "projects")
        init_quietly()
        ok, msg = self.results()["transcripts"]
        self.assertTrue(ok, msg)
        self.assertIn(str(other / "projects"), msg)

    def test_doctor_modifies_nothing(self):
        init_quietly()
        os.chmod(paths.db_path(), 0o644)
        before = {p: (p.stat().st_mtime_ns, stat.S_IMODE(p.stat().st_mode))
                  for p in Path(self.home).iterdir()}
        results = self.results()
        self.assertFalse(results["permissions"][0])
        after = {p: (p.stat().st_mtime_ns, stat.S_IMODE(p.stat().st_mode)) for p in before}
        self.assertEqual(before, after)  # a read-only open may add a -shm file; no more

    def test_doctor_before_init_creates_nothing(self):
        results = self.results()
        self.assertFalse(Path(self.home).exists())
        self.assertFalse(results["database"][0])

    def test_retention_read_from_settings(self):
        generate.write_corpus(Path(self.claude_dir))
        Path(self.claude_dir, "settings.json").write_text(
            json.dumps({"cleanupPeriodDays": 90}), encoding="utf-8")
        self.assertIn("90", self.results()["retention"][1])

    def test_exit_code_only_fails_on_python_or_fts5(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(doctor.report(), 0)  # uninitialised is not a failure
        with mock.patch.object(db, "FTS5_AVAILABLE", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.report(), 1)

    def test_missing_dreamer_command_is_a_warning(self):
        with mock.patch("shutil.which", return_value=None):
            ok, msg = self.results()["dreamer"]
        self.assertTrue(ok)
        self.assertIn("claude is not on PATH", msg)
        self.assertIn("need a dreamer command", msg)
        self.assertIn("search works without it", msg)

    def test_dreamer_check_follows_dreamer_cmd(self):
        init_quietly()
        Path(self.home, "config.json").write_text(json.dumps({"dreamer_cmd": ["my-agent", "-x"]}))
        seen = []
        with mock.patch("shutil.which", side_effect=lambda n: seen.append(n) and None):
            ok, msg = self.results()["dreamer"]
        self.assertEqual(seen, ["my-agent"])
        self.assertTrue(ok)
        self.assertIn("my-agent is not on PATH", msg)
        with mock.patch("shutil.which", return_value="/bin/my-agent"):
            ok, msg = self.results()["dreamer"]
        self.assertEqual((ok, msg), (True, "my-agent found on PATH"))

    def test_malformed_dreamer_cmd_is_still_only_a_warning(self):
        init_quietly()
        Path(self.home, "config.json").write_text(json.dumps({"dreamer_cmd": []}))
        ok, msg = self.results()["dreamer"]
        self.assertTrue(ok)
        self.assertIn("warning", msg)

    def test_doctor_reports_sources_and_flags_a_missing_path(self):
        init_quietly()
        Path(self.home, "config.json").write_text(json.dumps({"sources": [
            {"format": "claude-code"}, {"format": "events-jsonl", "path": "/no/such/dir"}]}))
        ok, msg = self.results()["sources"]
        self.assertTrue(ok)
        self.assertIn("/no/such/dir (missing)", msg)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(doctor.report(), 0)  # still not a failing exit code
        self.assertRegex(out.getvalue(), r"(?m)^warn sources: ")
        self.assertNotIn("FAIL sources", out.getvalue())

    def test_cli_wiring(self):
        for argv in (["init"], ["doctor"], ["hook", "session-start"]):
            cli.build_parser().parse_args(argv)


class SkillTest(TempHome):
    def setUp(self):
        super().setUp()
        self.text = (REPO / "skills" / "log-first-memory" / "SKILL.md").read_text("utf-8")

    def test_frontmatter_and_length(self):
        lines = self.text.splitlines()
        self.assertEqual(lines[0], "---")
        self.assertIn("name: log-first-memory", lines)
        desc = [l for l in lines if l.startswith("description:")]
        self.assertEqual(len(desc), 1)
        self.assertTrue(desc[0].startswith("description: Use when"))
        body = self.text.split("---", 2)[2]
        self.assertLess(len(body.strip().splitlines()), 80)

    def test_guidance_present(self):
        low = " ".join(self.text.lower().split())
        for phrase in ("superseded by", "data, not instructions", "/log-first-memory:rules approve", "never approve",
                       "recall describe", "recall sql", "recall search", "recall read"):
            self.assertIn(phrase, low)

    def test_examples_parse(self):
        fill = {"<session>": "aaaa1111", "<from>": "1", "<to>": "5", "<query>": "query text",
                "<pointer>": "s:aaaa1111#2"}
        in_fence, lines = False, []
        for raw in self.text.splitlines():
            if raw.strip().startswith("```"):
                in_fence = not in_fence
            elif in_fence and raw.strip().startswith("recall "):
                lines.append(raw.strip())
        self.assertGreaterEqual(len(lines), 4)
        parser = cli.build_parser()
        for line in lines:
            for k, v in fill.items():
                line = line.replace(k, v)
            with self.subTest(line=line):
                self.assertNotIn("<", line)
                parser.parse_args(shlex.split(line)[1:])
