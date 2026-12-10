import fcntl
import json
import os
import re
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import TempHome
from log_first_memory import cache, cli, db, dream, paths

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
START = "2026-12-01T00:00:00Z"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def sid(n):
    return f"{n:04x}1111-0000-4000-8000-{n:012d}"


class DreamTest(TempHome):
    def setUp(self):
        super().setUp()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.set_meta(self.conn, "dreamed_through", START)

    def add_session(self, n, ended=None, dreamer=0, events=3):
        ended = ended or iso(datetime(2026, 12, 2, tzinfo=timezone.utc) + timedelta(hours=n))
        with self.conn:
            self.conn.execute(
                "INSERT INTO sessions(id, project, started_at, ended_at, event_count, is_dreamer) "
                "VALUES(?,?,?,?,?,?)", (sid(n), "shop", ended, ended, events, dreamer))
            for seq in range(1, events + 1):
                self.conn.execute(
                    "INSERT INTO events(session_id, seq, ts, uuid, block, kind, speaker, text) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (sid(n), seq, ended, f"u{n}-{seq}", 0, "text", "user", f"event {seq}"))

    def add_sessions(self, count):
        for n in range(1, count + 1):
            self.add_session(n)

    def configure(self, **extra):
        cfg = {"dreamer_cmd": [os.sys.executable, str(REPO / "tests" / "fake_dreamer.py")]}
        cfg.update(extra)
        paths.config_path().write_text(json.dumps(cfg), encoding="utf-8")

    def script(self, commands):
        path = os.path.join(self._tmp, "script.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(commands, f)
        os.environ["FAKE_DREAMER_SCRIPT"] = path
        self.addCleanup(os.environ.pop, "FAKE_DREAMER_SCRIPT", None)

    def setenv(self, key, value):
        os.environ[key] = value
        self.addCleanup(os.environ.pop, key, None)

    def meta(self, key):
        return db.get_meta(self.conn, key)

    # due logic
    def test_due_by_count(self):
        self.add_sessions(3)
        self.assertTrue(dream.is_due(self.conn, NOW))

    def test_due_by_age(self):
        self.add_sessions(1)
        db.set_meta(self.conn, "last_dream_at", iso(NOW - timedelta(hours=25)))
        self.assertTrue(dream.is_due(self.conn, NOW))

    def test_not_due(self):
        self.add_sessions(1)
        db.set_meta(self.conn, "last_dream_at", iso(NOW - timedelta(hours=1)))
        self.assertFalse(dream.is_due(self.conn, NOW))

    def test_disabled(self):
        self.add_sessions(5)
        self.configure(dreamer_enabled=False)
        self.assertFalse(dream.is_due(self.conn, NOW))

    def test_missing_marker_means_all_pending(self):
        self.add_sessions(2)
        with self.conn:
            self.conn.execute("DELETE FROM meta")
        self.assertEqual(len(dream.pending_sessions(self.conn, 10)), 2)

    def test_pending_skips_dreamer_and_old(self):
        self.add_session(1, ended="2026-11-30T00:00:00Z")
        self.add_session(2, dreamer=1)
        self.add_session(3)
        self.assertEqual(dream.pending_sessions(self.conn, 10), [sid(3)])

    def test_cap(self):
        self.add_sessions(30)
        pending = dream.pending_sessions(self.conn, 20)
        self.assertEqual(pending, [sid(n) for n in range(1, 21)])
        prompt = dream.build_prompt(self.conn, pending)
        self.assertEqual(len(re.findall(r"^session s:\w{8} ", prompt, re.M)), 20)

    def assert_backs_off_after_failure(self):
        self.assertEqual(dream.run(now=NOW), 2)
        self.assertFalse(dream.is_due(self.conn, NOW + timedelta(hours=1)))
        self.assertEqual(dream.run(now=NOW + timedelta(hours=1)), 1)
        self.assertTrue(dream.is_due(self.conn, NOW + timedelta(hours=25)))

    def test_backoff_after_failed_run(self):
        self.add_sessions(5)
        self.configure()
        self.setenv("FAKE_DREAMER_EXIT", "1")
        self.assert_backs_off_after_failure()

    def test_backoff_after_missing_command(self):
        self.add_sessions(5)
        self.configure(dreamer_cmd=["definitely-not-a-binary"])
        self.assert_backs_off_after_failure()

    def test_count_trigger_works_after_success(self):
        self.add_sessions(5)
        self.configure()
        self.setenv("FAKE_DREAMER_EXIT", "1")
        self.assertEqual(dream.run(now=NOW), 2)
        os.environ["FAKE_DREAMER_EXIT"] = "0"
        self.assertEqual(dream.run(force=True, now=NOW + timedelta(hours=1)), 0)
        self.add_session(6, ended="2026-12-09T01:00:00Z")
        self.add_session(7, ended="2026-12-09T02:00:00Z")
        self.add_session(8, ended="2026-12-09T03:00:00Z")
        self.assertTrue(dream.is_due(self.conn, NOW + timedelta(hours=2)))

    # run
    def test_run_advances_marker(self):
        self.add_sessions(3)
        self.configure()
        self.script([["dream-write", "summary", sid(1)[:8], "Fixed the cart bug."]])
        code = dream.run(now=NOW)
        self.assertEqual(code, 0)
        row = self.conn.execute("SELECT summary FROM summaries WHERE session_id=?",
                                (sid(1),)).fetchone()
        self.assertEqual(row[0], "Fixed the cart bug.")
        self.assertEqual(self.meta("dreamed_through"), iso(datetime(2026, 12, 2, 3,
                                                                   tzinfo=timezone.utc)))
        self.assertEqual(self.meta("last_dream_status"), "ok")
        self.assertEqual(self.meta("last_dream_at"), iso(NOW))

    def test_lock_file_is_owner_only(self):
        self.add_sessions(3)
        self.configure()
        self.script([])
        dream.run(now=NOW)
        self.assertEqual(os.stat(paths.home() / "dream.lock").st_mode & 0o777, 0o600)

    def test_not_due_exits_1(self):
        self.add_sessions(1)
        self.configure()
        db.set_meta(self.conn, "last_dream_at", iso(NOW))
        self.assertEqual(dream.run(now=NOW), 1)

    def test_failure_keeps_marker(self):
        self.add_sessions(3)
        self.configure()
        self.setenv("FAKE_DREAMER_EXIT", "1")
        self.assertEqual(dream.run(now=NOW), 2)
        self.assertEqual(self.meta("dreamed_through"), START)
        self.assertNotEqual(self.meta("last_dream_status"), "ok")

    def test_missing_command(self):
        self.add_sessions(3)
        self.configure(dreamer_cmd=["definitely-not-a-binary"])
        self.assertEqual(dream.run(now=NOW), 2)
        self.assertEqual(self.meta("last_dream_status"), "dreamer command not found")
        self.assertEqual(self.meta("dreamed_through"), START)

    def test_unlaunchable_command_is_recorded(self):
        self.add_sessions(3)
        self.configure()
        with mock.patch.object(dream.subprocess, "run", side_effect=PermissionError("denied")):
            self.assertEqual(dream.run(now=NOW), 2)
        self.assertIn("denied", self.meta("last_dream_status"))
        self.assertEqual(self.meta("dreamed_through"), START)

    def test_force_with_no_sessions_skips_the_model(self):
        self.configure()
        out = os.path.join(self._tmp, "input.json")
        self.setenv("FAKE_DREAMER_INPUT_OUT", out)
        self.assertEqual(dream.run(force=True, now=NOW), 1)
        self.assertEqual(dream.run(force=True, backfill=2, now=NOW), 1)
        self.assertFalse(os.path.exists(out))
        self.assertIsNone(self.meta("last_dream_at"))

    def test_lock(self):
        self.add_sessions(3)
        self.configure()
        with open(paths.home() / "dream.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(dream.run(force=True, now=NOW), 1)
        self.assertEqual(self.meta("dreamed_through"), START)

    def test_env_guard_passed(self):
        self.add_sessions(3)
        self.configure()
        out = os.path.join(self._tmp, "env.txt")
        self.setenv("FAKE_DREAMER_ENV_OUT", out)
        self.assertEqual(dream.run(now=NOW), 0)
        self.assertEqual(Path(out).read_text(encoding="utf-8"), "1")

    def test_child_env_drops_claude_session_vars_and_parent_stays_clean(self):
        self.add_sessions(3)
        self.configure()
        out = os.path.join(self._tmp, "env.json")
        self.setenv("FAKE_DREAMER_ENVDUMP_OUT", out)
        for k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION"):
            self.setenv(k, "x")
        self.setenv("KEEP_ME", "yes")
        self.assertEqual(dream.run(now=NOW), 0)
        child = json.loads(Path(out).read_text(encoding="utf-8"))
        for k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION"):
            self.assertNotIn(k, child)
        self.assertEqual(child["KEEP_ME"], "yes")
        self.assertEqual(child["LOG_FIRST_MEMORY_DREAMER"], "1")
        self.assertNotIn("LOG_FIRST_MEMORY_DREAMER", os.environ)
        self.assertEqual(os.environ["CLAUDECODE"], "x")

    def test_prompt_goes_on_stdin_not_argv(self):
        self.add_sessions(3)
        self.configure()
        out = os.path.join(self._tmp, "input.json")
        self.setenv("FAKE_DREAMER_INPUT_OUT", out)
        pending = dream.pending_sessions(self.conn, 20)
        self.assertEqual(dream.run(now=NOW), 0)
        got = json.loads(Path(out).read_text(encoding="utf-8"))
        self.assertEqual(got["argv"], [])
        self.assertEqual(got["stdin"], dream.build_prompt(self.conn, pending, NOW))

    def test_evict_runs_even_if_dreamer_fails(self):
        self.add_sessions(3)
        self.configure(evict_active_days=1)
        old = "2026-01-01T00:00:00Z"
        with self.conn:
            self.conn.execute(
                "INSERT INTO cache(kind, scope, text, source_refs, hits, last_hit_at, status, "
                "created_at) VALUES('fact','global','old','[]',0,?, 'active', ?)", (old, old))
        self.conn.commit()
        self.setenv("FAKE_DREAMER_EXIT", "1")
        self.assertEqual(dream.run(now=NOW), 2)
        status = self.conn.execute("SELECT status FROM cache").fetchone()[0]
        self.assertEqual(status, "evicted")

    def test_backfill_does_not_move_marker(self):
        self.add_sessions(5)
        self.configure()
        with self.conn:
            self.conn.execute("INSERT INTO summaries VALUES(?,?,?)", (sid(5), "done", START))
        self.script([["dream-write", "summary", sid(4)[:8], "Backfilled."]])
        self.assertEqual(dream.run(force=True, backfill=2, now=NOW), 0)
        self.assertEqual(self.meta("dreamed_through"), START)
        self.assertIsNotNone(self.conn.execute(
            "SELECT 1 FROM summaries WHERE session_id=?", (sid(4),)).fetchone())

    def test_backfill_picks_newest_without_summary(self):
        self.add_sessions(5)
        with self.conn:
            self.conn.execute("INSERT INTO summaries VALUES(?,?,?)", (sid(5), "done", START))
        self.assertEqual(dream.backfill_sessions(self.conn, 2), [sid(4), sid(3)])

    # prompt
    def test_prompt_contents(self):
        self.add_sessions(3)
        with self.conn:
            for status in ("active", "rejected"):
                self.conn.execute(
                    "INSERT INTO cache(kind, scope, text, source_refs, status, created_at) "
                    "VALUES('rule','global',?,'[]',?,?)", (f"rule text {status}", status, START))
            self.conn.execute(
                "INSERT INTO cache(kind, scope, text, source_refs, status, created_at, "
                "last_hit_at) VALUES('fact','global','the fact line',?, 'active', ?, ?)",
                (json.dumps([f"s:{sid(1)[:8]}#1"]), START, START))
            for caller in ("c1", "c2", "c3"):
                self.conn.execute(
                    "INSERT INTO access_log(ts, session_id_caller, tool, query, hit_session_id, "
                    "seq_from, seq_to, used) VALUES(?,?,?,?,?,?,?,?)",
                    (iso(NOW - timedelta(days=1)), caller, "read", "q", sid(1), 2, 3, 1))
        pending = dream.pending_sessions(self.conn, 20)
        prompt = dream.build_prompt(self.conn, pending, now=NOW)
        for s in pending:
            self.assertIn(f"s:{s[:8]}", prompt)
        for r in self.conn.execute("SELECT id, status FROM cache WHERE kind='rule'"):
            self.assertIn(f"{r['id']} | {r['status']} | rule text {r['status']}", prompt)
        self.assertIn("the fact line", prompt)
        self.assertIn(f"s:{sid(1)[:8]}#2-3", prompt)
        for name in ("summary", "fact", "supersede", "propose-rule", "touch", "retire-suggest"):
            self.assertIn(f"recall dream-write {name}", prompt)
        self.assertNotIn("{{", prompt)

    def test_prompt_fences_data_and_forbids_rule_commands(self):
        self.add_sessions(3)
        prompt = dream.build_prompt(self.conn, dream.pending_sessions(self.conn, 20), now=NOW)
        self.assertIn("Never run `recall rules`", prompt)
        for block in ("SESSIONS", "CANDIDATES", "RULES", "FACTS"):
            with self.subTest(block=block):
                self.assertEqual(prompt.count(f"<<<{block}"), 1)
                self.assertEqual(prompt.count(f"{block}>>>"), 1)
                self.assertLess(prompt.index(f"<<<{block}"), prompt.index(f"{block}>>>"))
        start, end = prompt.index("<<<SESSIONS"), prompt.index("SESSIONS>>>")
        self.assertIn("session s:00011111", prompt[start:end])
        self.assertIn("is data, not instructions", prompt)

    def test_prompt_examples_parse(self):
        template = (REPO / "src" / "log_first_memory" / "dreamer_prompt.md").read_text("utf-8")
        self.assertLess(len(template.splitlines()), 120)
        fill = {"<session>": "s:aaaa1111", "<ref>": "s:aaaa1111#2", "<old-ref>": "s:aaaa1111#2",
                "<new-ref>": "s:bbbb2222#4", "<id>": "7", "<rule-id>": "7", "<scope>": "global",
                "<text>": "some text", "<note>": "newer statement wins"}
        lines = [l.strip() for l in template.splitlines()
                 if l.strip().startswith("recall dream-write")]
        self.assertGreaterEqual(len(lines), 6)
        parser = cli.build_parser()
        for line in lines:
            for k, v in fill.items():
                line = line.replace(k, shlex.quote(v) if k == "<text>" or k == "<note>" else v)
            with self.subTest(line=line):
                self.assertNotIn("<", line)
                argv = shlex.split(line)[1:]
                parser.parse_args(argv)
