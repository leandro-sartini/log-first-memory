import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import cli, db, paths
from log_first_memory.ingest import claude_code

REPO = Path(__file__).resolve().parent.parent


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class CliTest(TempHome):
    def ingest(self):
        generate.write_corpus(Path(self.claude_dir))
        conn = db.connect()
        claude_code.ingest_all(conn)
        conn.close()

    def test_cli_bad_session(self):
        self.ingest()
        code, out, err = run_cli("read", "zzzz", "1-5")
        self.assertEqual(code, 2)
        self.assertIn("no session matches", err)
        self.assertEqual(out, "")

    def test_not_initialised(self):
        # Hooks fire inside the dreamer's own session and are no-ops there; never fail them.
        for argv in (["describe"], ["read", "aaaa", "1-2"], ["sql", "SELECT 1"]):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(err, "log-first-memory is not initialised. Run: recall init\n")
        self.assertFalse(paths.db_path().exists())

    def test_sql_error_exit(self):
        self.ingest()
        code, _, err = run_cli("sql", "DELETE FROM events")
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_dreamer_may_only_run_five_commands(self):
        self.ingest()
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        for argv in (["rules"], ["rules", "approve", "1"], ["ingest"], ["dream"], ["render"],
                     ["stats"], ["init"], ["doctor"]):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertIn("dreamer", err)
        # Hooks fire inside the dreamer's own session and are no-ops there; never fail them.
        for argv in (["describe"], ["search", "health"], ["sql", "SELECT 1"],
                     ["read", "aaaa0001", "1-2"]):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], 0)

    def test_bad_range(self):
        self.ingest()
        code, _, err = run_cli("read", "aaaa0001", "5-1")
        self.assertEqual(code, 2)
        self.assertIn("bad range", err)

    def test_ingest_command(self):
        generate.write_corpus(Path(self.claude_dir))
        code, out, _ = run_cli("ingest")
        self.assertEqual(code, 0)
        self.assertIn("files", out)
        code, out, _ = run_cli("describe")
        self.assertEqual(code, 0)

    def load_shim(self):
        loader = importlib.machinery.SourceFileLoader("recall_shim", str(REPO / "bin" / "recall"))
        spec = importlib.util.spec_from_loader("recall_shim", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    def test_python_version_guard(self):
        guard = self.load_shim().version_guard
        line = ("log-first-memory needs Python 3.10 or newer (found 3.9); "
                "memory is disabled.\n")
        self.assertEqual(guard(["hook", "session-start"], (3, 9, 1)), (0, line, ""))
        self.assertEqual(guard(["hook", "session-end"], (3, 9, 1)), (0, "", ""))
        self.assertEqual(guard(["search", "x"], (3, 9, 1)), (1, "", line))
        self.assertEqual(guard([], (3, 6, 0)), (1, "", line.replace("3.9", "3.6")))
        for argv in (["hook", "session-start"], ["search", "x"], []):
            self.assertIsNone(guard(argv, (3, 10, 0)))
            self.assertIsNone(guard(argv, (3, 14, 2)))

    def test_bin_shim(self):
        self.ingest()
        shim = REPO / "bin" / "recall"
        self.assertTrue(shim.stat().st_mode & 0o100)
        p = subprocess.run([str(shim), "describe"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("pointer format", p.stdout)
