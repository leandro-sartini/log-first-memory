import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory.ingest import claude_code
from log_first_memory import cache, cli, db, doctor, dream, hooks, paths, rules

REPO = Path(__file__).resolve().parent.parent
PROPOSAL = ("1 rule proposal(s) are waiting for the user's decision. "
            "Tell the user to type /log-first-memory:rules to see them")


def run_hook(name, stdin):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            mock.patch("sys.stdin", io.StringIO(stdin)):
        code = cli.main(["hook", name])
    return code, out.getvalue(), err.getvalue()


class HooksTest(TempHome):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(dream, "spawn_detached")
        self.spawn = patcher.start()
        self.addCleanup(patcher.stop)
        self.corpus = None

    def init(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.init(), 0)

    def write_corpus(self):
        self.corpus = generate.write_corpus(Path(self.claude_dir))

    def count(self, table="events"):
        conn = db.connect()
        try:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()

    def add_fact(self, text, scope="global"):
        conn = db.connect()
        try:
            cache.add_fact(conn, text, [], scope)
        finally:
            conn.close()

    def test_start_uninitialised_message(self):
        out = hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertEqual(out, "log-first-memory is installed but not initialised. "
                              "Run: recall init")
        self.assertFalse(paths.db_path().exists())

    def test_start_renders_project_scope(self):
        self.init()
        self.add_fact("global fact one")
        self.add_fact("shop fact one", paths.project_slug(generate.SHOP_CWD))
        self.add_fact("blog fact one", paths.project_slug(generate.BLOG_CWD))
        out = hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertIn("global fact one", out)
        self.assertIn("shop fact one", out)
        self.assertNotIn("blog fact one", out)

    def test_start_reports_proposals(self):
        self.init()
        self.write_corpus()
        conn = db.connect()
        try:
            claude_code.ingest_all(conn)
            sid = self.corpus["basic"]["session_id"][:8]
            rules.propose(conn, f"s:{sid}#1", text="always run the tests", standing=True)
        finally:
            conn.close()
        out = hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertTrue(out.endswith(PROPOSAL), out)

    def test_start_no_proposal_line_when_none(self):
        self.init()
        self.assertNotIn("rule proposal", hooks.session_start({"cwd": generate.SHOP_CWD}))

    def test_start_output_cap(self):
        self.init()
        for i in range(150):
            self.add_fact(f"fact {i} " + "word " * 60)
        out = hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertLessEqual(len(out), 9900)
        self.assertIn("fact", out)

    def test_start_catches_up(self):
        self.init()
        self.assertEqual(self.count(), 0)
        self.write_corpus()
        hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertGreater(self.count(), 0)

    def test_start_skips_unchanged_files(self):
        self.write_corpus()
        self.init()
        with mock.patch("log_first_memory.ingest.claude_code._ingest",
                        side_effect=AssertionError("re-read unchanged file")):
            hooks.session_start({"cwd": generate.SHOP_CWD})

    def test_start_returns_block_when_ingest_raises(self):
        self.init()
        self.add_fact("pinned fact survives")
        with mock.patch.object(claude_code, "ingest_all", side_effect=RuntimeError("boom")):
            out = hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertIn("pinned fact survives", out)

    def test_start_returns_block_when_due_check_raises(self):
        self.init()
        self.add_fact("pinned fact survives")
        with mock.patch.object(dream, "is_due", side_effect=RuntimeError("boom")):
            out = hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertIn("pinned fact survives", out)

    def test_end_ingests_given_transcript(self):
        self.init()
        self.write_corpus()
        hooks.session_end({"transcript_path": str(self.corpus["basic"]["path"])})
        conn = db.connect()
        try:
            sessions = [r[0] for r in conn.execute("SELECT id FROM sessions")]
        finally:
            conn.close()
        self.assertEqual(sessions, [self.corpus["basic"]["session_id"]])

    def test_end_missing_transcript_is_fine(self):
        self.init()
        hooks.session_end({"transcript_path": "/nonexistent/x.jsonl"})
        hooks.session_end({})

    def test_spawn_when_due(self):
        self.init()
        with mock.patch.object(dream, "is_due", return_value=True):
            hooks.session_start({"cwd": generate.SHOP_CWD})
            self.assertEqual(self.spawn.call_count, 1)
            hooks.session_end({})
            self.assertEqual(self.spawn.call_count, 2)

    def test_no_spawn_when_not_due(self):
        self.init()
        with mock.patch.object(dream, "is_due", return_value=False):
            hooks.session_start({"cwd": generate.SHOP_CWD})
            hooks.session_end({})
        self.spawn.assert_not_called()

    def test_hooks_noop_for_dreamer(self):
        self.init()
        self.write_corpus()
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        with mock.patch.object(db, "connect", side_effect=AssertionError("opened db")), \
                mock.patch.object(dream, "is_due", return_value=True):
            self.assertEqual(hooks.session_start({"cwd": generate.SHOP_CWD}), "")
            self.assertIsNone(hooks.session_end(
                {"transcript_path": str(self.corpus["basic"]["path"])}))
        self.spawn.assert_not_called()
        del os.environ["LOG_FIRST_MEMORY_DREAMER"]
        self.assertEqual(self.count(), 0)

    def test_hook_cli_never_fails(self):
        self.init()
        for name in ("session-start", "session-end"):
            for stdin in ("not json", "[1, 2]", "",
                          json.dumps({"transcript_path": "/nonexistent/x.jsonl",
                                      "cwd": 5})):
                with self.subTest(name=name, stdin=stdin):
                    code, out, err = run_hook(name, stdin)
                    self.assertEqual((code, err), (0, ""))
                    if name == "session-end" or not stdin.startswith("{"):
                        self.assertEqual(out, "")

    def test_hook_cli_swallows_crashes(self):
        with mock.patch.object(hooks, "session_start", side_effect=RuntimeError("boom")):
            self.assertEqual(run_hook("session-start", "{}"), (0, "", ""))

    def test_hook_cli_prints_start_output(self):
        code, out, err = run_hook("session-start", json.dumps({"cwd": "/x"}))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("not initialised", out)

    def test_hooks_json_valid(self):
        data = json.loads((REPO / "hooks" / "hooks.json").read_text("utf-8"))
        for event, arg in (("SessionStart", "session-start"), ("SessionEnd", "session-end")):
            command = data["hooks"][event][0]["hooks"][0]["command"]
            self.assertIn("${CLAUDE_PLUGIN_ROOT}/bin/recall", command)
            self.assertTrue(command.endswith(f"hook {arg}"))

    def test_manifests_valid(self):
        plugin = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text("utf-8"))
        market = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text("utf-8"))
        self.assertEqual(plugin["name"], "log-first-memory")
        self.assertEqual(plugin["version"], "0.1.0")
        self.assertTrue(plugin["description"])
        self.assertTrue(plugin["author"]["name"])
        self.assertEqual(market["name"], "log-first-memory")
        self.assertTrue(market["owner"]["name"])
        self.assertEqual(market["plugins"], [{"name": "log-first-memory", "source": "./"}])
        for text in (json.dumps(plugin), json.dumps(market)):
            self.assertNotIn("@", text)
