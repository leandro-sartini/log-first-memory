import io
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempHome
from tests.test_cli import run_cli
from log_first_memory import cli, db, paths, query, refs, rules
from log_first_memory.ingest import events_jsonl


class LogTest(TempHome):
    @staticmethod
    def sid(session, agent="unknown"):
        return events_jsonl.stored_session_id(agent, session)

    def inbox_file(self, agent, session):
        return Path(self.home) / "inbox" / agent / f"{session}.jsonl"

    def rows(self, sql="SELECT * FROM events ORDER BY id"):
        conn = db.connect()
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_log_appends_a_line_and_ingests_it(self):
        code, out, err = run_cli("log", "--session", "sess-1", "--role", "user",
                                 "--agent", "robo", "--project", "shop", "Use tabs, not spaces.")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.strip(), f"s:{self.sid('sess-1', 'robo')[:8]}#1")
        line = json.loads(self.inbox_file("robo", "sess-1").read_text())
        self.assertEqual((line["session"], line["role"], line["text"], line["agent"],
                          line["project"]), ("sess-1", "user", "Use tabs, not spaces.",
                                             "robo", "shop"))
        ev = self.rows()[0]
        self.assertEqual((ev["speaker"], ev["kind"], ev["text"]),
                         ("user", "user_text", "Use tabs, not spaces."))
        s = self.rows("SELECT * FROM sessions")[0]
        self.assertEqual((s["agent"], s["project"]), ("robo", "shop"))

    def test_pointer_counts_up_and_reingest_adds_nothing(self):
        for i in (1, 2, 3):
            _, out, _ = run_cli("log", "--session", "sess-1", "--role", "agent", f"reply {i}")
            self.assertEqual(out.strip(), f"s:{self.sid('sess-1')[:8]}#{i}")
        code, out, _ = run_cli("ingest")
        self.assertEqual(code, 0)
        self.assertIn("ingested 0 events", out)
        self.assertEqual(len(self.rows()), 3)

    def test_role_tool_and_tool_name_and_ts(self):
        code, out, _ = run_cli("log", "--session", "s", "--role", "tool", "--tool", "Shell",
                               "--ts", "2026-03-04T05:06:07Z", "ls output")
        self.assertEqual(code, 0)
        ev = self.rows()[0]
        self.assertEqual((ev["speaker"], ev["kind"], ev["tool"], ev["ts"]),
                         ("tool", "tool_result", "Shell", "2026-03-04T05:06:07.000Z"))
        self.assertEqual(self.rows("SELECT agent FROM sessions")[0][0], "unknown")

    def test_text_from_stdin_when_no_argument(self):
        with mock.patch("sys.stdin", io.StringIO("line one\nline two\n")):
            code, out, _ = run_cli("log", "--session", "s", "--role", "agent")
        self.assertEqual(code, 0)
        self.assertEqual(self.rows()[0]["text"], "line one\nline two")

    def test_empty_text_and_bad_ts_are_errors(self):
        with mock.patch("sys.stdin", io.StringIO("  \n")):
            code, _, err = run_cli("log", "--session", "s", "--role", "agent")
        self.assertEqual(code, 2)
        self.assertIn("text", err)
        code, _, err = run_cli("log", "--session", "s", "--role", "agent", "--ts", "yesterday", "x")
        self.assertEqual(code, 2)
        self.assertIn("ISO 8601", err)
        self.assertEqual(self.rows(), [])

    def test_path_parts_are_sanitised(self):
        code, out, _ = run_cli("log", "--session", "../../etc/passwd", "--role", "agent",
                               "--agent", "a/b c", "x")
        self.assertEqual(code, 0)
        inbox = Path(self.home) / "inbox"
        files = [p for p in inbox.rglob("*") if p.is_file()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent.name, "a_b_c")
        self.assertEqual(files[0].relative_to(inbox).parts[0], "a_b_c")
        self.assertNotIn("/", files[0].name)
        self.assertTrue(files[0].name.endswith(".jsonl"))
        code, _, err = run_cli("log", "--session", " ", "--role", "agent", "z")
        self.assertEqual(code, 2)
        for evil in ("..", "."):
            code, _, _ = run_cli("log", "--session", evil, "--role", "agent", "--agent", evil, "y")
            self.assertEqual(code, 0)
        for p in inbox.rglob("*"):
            self.assertTrue(str(p.resolve()).startswith(str(inbox.resolve())))

    def test_modes_are_private(self):
        run_cli("log", "--session", "s", "--role", "agent", "--agent", "robo", "x")
        inbox = Path(self.home) / "inbox"
        for d in (inbox, inbox / "robo"):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.inbox_file("robo", "s").stat().st_mode), 0o600)

    def test_appends_with_o_append(self):
        flags = []
        real = os.open

        def spy(path, fl, *a, **k):
            if str(path).endswith(".jsonl"):
                flags.append(fl)
            return real(path, fl, *a, **k)

        with mock.patch("os.open", spy):
            run_cli("log", "--session", "s", "--role", "agent", "x")
        self.assertTrue(flags and all(f & os.O_APPEND for f in flags))

    def test_logged_user_event_can_be_rule_evidence_but_tool_cannot(self):
        run_cli("log", "--session", "sess-1", "--role", "user", "Always run the linter.")
        run_cli("log", "--session", "sess-1", "--role", "tool", "--tool", "Shell", "output")
        conn = db.connect()
        self.addCleanup(conn.close)
        prefix = self.sid("sess-1")[:8]
        self.assertEqual(rules.propose(conn, f"s:{prefix}#1", text="Run the linter.")[1],
                         "candidate")
        with self.assertRaises(rules.RuleError):
            rules.propose(conn, f"s:{prefix}#2", text="x")

    def test_refused_for_the_dreamer(self):
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        code, _, err = run_cli("log", "--session", "s", "--role", "user", "x")
        self.assertEqual(code, 2)
        self.assertIn("dreamer", err)
        self.assertFalse((Path(self.home) / "inbox").exists())
        self.assertNotIn("log", cli.DREAMER_COMMANDS)

    def test_handler_refuses_the_dreamer_even_if_called_directly(self):
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        args = cli.build_parser().parse_args(
            ["log", "--session", "s", "--role", "agent", "x"])
        with self.assertRaises(ValueError):
            cli._cmd_log(args)

    def test_user_role_refused_inside_claude_code(self):
        os.environ["CLAUDECODE"] = "1"
        code, out, err = run_cli("log", "--session", "s", "--role", "user", "I approve")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("Claude Code", err)
        self.assertFalse((Path(self.home) / "inbox").exists())

    def test_other_roles_still_work_inside_claude_code(self):
        os.environ["CLAUDECODE"] = "1"
        code, _, _ = run_cli("log", "--session", "s", "--role", "agent", "x")
        self.assertEqual(code, 0)

    def test_user_role_allowed_when_claudecode_is_not_one(self):
        os.environ["CLAUDECODE"] = "0"
        code, _, _ = run_cli("log", "--session", "s", "--role", "user", "x")
        self.assertEqual(code, 0)

    def test_a_partial_earlier_line_does_not_swallow_the_new_event(self):
        run_cli("log", "--session", "s", "--role", "agent", "one")
        path = self.inbox_file("unknown", "s")
        with open(path, "ab") as f:
            f.write(b'{"session": "s", "role": "agent", "te')  # a writer died mid-line
        code, out, _ = run_cli("log", "--session", "s", "--role", "agent", "two")
        self.assertEqual(code, 0)
        self.assertTrue(out.strip().endswith("#2"))
        self.assertEqual([r["text"] for r in self.rows()], ["one", "two"])

    def test_session_ids_that_share_a_prefix_get_distinct_pointers(self):
        _, p1, _ = run_cli("log", "--session", "session-1", "--role", "agent", "first one")
        _, p2, _ = run_cli("log", "--session", "session-2", "--role", "agent", "second one")
        self.assertNotEqual(p1.split("#")[0], p2.split("#")[0])
        for ptr, word in ((p1, "first"), (p2, "second")):
            prefix, seq = refs.parse_ref(ptr.strip())
            self.assertIn(f"{word} one", query.read_window(prefix, seq, seq))

    def test_session_name_with_spaces_gets_a_parseable_pointer(self):
        _, out, _ = run_cli("log", "--session", "my session", "--role", "agent", "x")
        prefix, seq = refs.parse_ref(out.strip())
        self.assertEqual(seq, 1)
        row = self.rows("SELECT id, name FROM sessions")[0]
        self.assertEqual((row["id"], row["name"]), (self.sid("my session"), "my session"))
        self.assertEqual(row["id"], f"{row['id'][:8]}.my_session")

    def test_stored_id_is_truncated_and_the_raw_name_is_kept(self):
        name = "x" * 200
        run_cli("log", "--session", name, "--role", "agent", "x")
        row = self.rows("SELECT id, name FROM sessions")[0]
        self.assertEqual(row["name"], name)
        self.assertEqual(len(row["id"]), 8 + 1 + 64)

    def test_same_session_name_under_two_agents_is_two_sessions(self):
        _, pa, _ = run_cli("log", "--session", "run", "--role", "agent", "--agent", "A", "x")
        _, pb, _ = run_cli("log", "--session", "run", "--role", "agent", "--agent", "B", "y")
        self.assertNotEqual(pa.split("#")[0], pb.split("#")[0])
        self.assertEqual(len(self.rows("SELECT id FROM sessions")), 2)
        self.assertTrue(pa.strip().endswith("#1") and pb.strip().endswith("#1"))

    def test_a_claude_code_session_id_cannot_be_joined_through_log(self):
        native = "4f2a9c1e-1111-2222-3333-444455556666"
        conn = db.connect()
        with conn:
            conn.execute("INSERT INTO sessions(id, event_count) VALUES(?, 1)", (native,))
            conn.execute("INSERT INTO events(session_id, seq, uuid, block, kind, speaker, text) "
                         "VALUES(?, 1, 'u1', 0, 'user_text', 'user', 'native')", (native,))
        conn.close()
        _, out, _ = run_cli("log", "--session", native, "--role", "agent", "forged")
        self.assertEqual(out.strip().split("#")[1], "1")
        self.assertEqual(len(self.rows("SELECT id FROM sessions")), 2)
        self.assertEqual(self.rows("SELECT count(*) FROM events WHERE session_id=?"
                                   .replace("?", f"'{native}'"))[0][0], 1)
        self.assertEqual(self.rows("SELECT agent FROM sessions WHERE id="
                                   f"'{native}'")[0][0], "claude-code")

if __name__ == "__main__":
    unittest.main()
