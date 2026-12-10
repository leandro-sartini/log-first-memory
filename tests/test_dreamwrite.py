import os
from pathlib import Path
from unittest import mock
from datetime import datetime, timedelta, timezone

from tests.helpers import TempHome
from tests.test_cli import run_cli
from log_first_memory import cache, db, dreamwrite, rules

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
SID = "aaaa1111-0000-4000-8000-000000000001"
DREAM = "dddd9999-0000-4000-8000-000000000009"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class DreamWriteTest(TempHome):
    def setUp(self):
        super().setUp()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        with self.conn:
            for sid, dreamer in ((SID, 0), (DREAM, 1)):
                self.conn.execute(
                    "INSERT INTO sessions(id, project, started_at, ended_at, event_count, is_dreamer) "
                    "VALUES(?,?,?,?,?,?)", (sid, "shop", iso(NOW), iso(NOW), 10, dreamer))
            for seq in range(1, 11):
                self.conn.execute(
                    "INSERT INTO events(session_id, seq, ts, uuid, block, kind, speaker, text) "
                    "VALUES(?,?,?,?,?,?,?,?)", (SID, seq, iso(NOW + timedelta(minutes=seq)),
                                                f"u{seq}", 0, "text", "user", f"event {seq}"))

    def make_candidate(self):
        with self.conn:
            for caller in ("c1", "c2", "c3"):
                self.conn.execute(
                    "INSERT INTO access_log(ts, session_id_caller, tool, query, hit_session_id, "
                    "seq_from, seq_to, used) VALUES(?,?,?,?,?,?,?,?)",
                    (iso(NOW - timedelta(days=1)), caller, "read", "q", SID, 2, 4, 1))

    def test_dream_write_guard(self):
        code, _, err = run_cli("dream-write", "summary", SID[:8], "text")
        self.assertEqual(code, 2)
        self.assertIn("only available to the dreamer", err)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM summaries").fetchone()[0], 0)
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        self.assertEqual(run_cli("dream-write", "summary", SID[:8], "text")[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM summaries").fetchone()[0], 1)

    def test_summary_validation(self):
        with self.assertRaises(ValueError):
            dreamwrite.summary("nope", "text")
        with self.assertRaises(ValueError):
            dreamwrite.summary(SID, "x" * 601)
        with self.assertRaises(ValueError):
            dreamwrite.summary(SID, "  ")
        with self.assertRaises(ValueError):
            dreamwrite.summary(DREAM, "text")
        self.assertIn("summary", dreamwrite.summary(SID, "x" * 600))

    def test_fact_needs_candidate(self):
        with self.assertRaisesRegex(ValueError, "no promotion candidate covers these refs"):
            dreamwrite.fact("Deploys go to staging.", ["s:aaaa1111#3"], "global", now=NOW)
        self.make_candidate()
        with self.assertRaisesRegex(ValueError, "no promotion candidate"):
            dreamwrite.fact("Deploys go to staging.", ["s:aaaa1111#9"], "global", now=NOW)
        self.assertIn("fact", dreamwrite.fact("Deploys go to staging.", ["s:aaaa1111#3"],
                                              "global", now=NOW))
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM cache WHERE kind='fact'").fetchone()[0], 1)

    def test_fact_refused_when_every_source_is_tool_output_or_bulk(self):
        self.make_candidate()
        with self.conn:
            self.conn.execute("UPDATE events SET kind='tool_result' WHERE seq=3")
            self.conn.execute("UPDATE events SET bulk=1 WHERE seq=4")
        with self.assertRaisesRegex(ValueError, "conversational source"):
            dreamwrite.fact("Deploys go to staging.", ["s:aaaa1111#3", "s:aaaa1111#4"],
                            "global", now=NOW)
        self.assertIn("pinned", dreamwrite.fact("Deploys go to staging.",
                                                ["s:aaaa1111#3", "s:aaaa1111#2"], "global", now=NOW))

    def test_touch_and_supersede_and_retire_suggest(self):
        self.make_candidate()
        dreamwrite.fact("Deploys go to staging.", ["s:aaaa1111#3"], "global", now=NOW)
        cid = self.conn.execute("SELECT id FROM cache").fetchone()[0]
        dreamwrite.touch(cid, SID, now=NOW)
        self.assertEqual(self.conn.execute("SELECT hits FROM cache").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            dreamwrite.touch(999, SID)
        with self.assertRaises(ValueError):
            dreamwrite.touch(cid, "nope")
        dreamwrite.supersede("s:aaaa1111#3", "s:aaaa1111#8", "changed", now=NOW)
        self.assertEqual(self.conn.execute("SELECT status FROM cache").fetchone()[0], "replaced")
        with self.assertRaises(ValueError):
            dreamwrite.retire_suggest(999)


    def test_every_prompt_example_runs_with_an_s_prefixed_session(self):
        prompt = (Path(dreamwrite.__file__).with_name("dreamer_prompt.md")
                  .read_text(encoding="utf-8"))
        sess = f"s:{SID[:8]}"
        with self.conn:  # seq 2 and 5 are typed user messages
            self.conn.execute("UPDATE events SET kind='user_text', sidechain=0, bulk=0")
        self.make_candidate()
        rid, _ = rules.propose(self.conn, f"{sess}#2", text="Use spaces.", standing=True)
        rules.approve(self.conn, rid)
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        with mock.patch.object(cache, "_now", side_effect=lambda n: n or NOW):
            forms = [
                ("summary", ["summary", sess, "what happened"]),
                ("fact", ["fact", "Deploys go to staging.", "--ref", f"{sess}#3",
                          "--scope", "global"]),
                ("supersede", ["supersede", f"{sess}#3", f"{sess}#8", "changed"]),
                ("propose-rule", ["propose-rule", f"{sess}#5", "--text", "Be brief.",
                                  "--scope", "global"]),
                ("propose-rule", ["propose-rule", f"{sess}#5", "--matches", str(rid)]),
                ("touch", ["touch", str(rid), sess]),
                ("retire-suggest", ["retire-suggest", str(rid)]),
            ]
            for name, argv in forms:
                with self.subTest(argv=argv):
                    self.assertIn(f"recall dream-write {name}", prompt)
                    code, out, err = run_cli("dream-write", *argv)
                    self.assertEqual((code, err), (0, ""), out)
