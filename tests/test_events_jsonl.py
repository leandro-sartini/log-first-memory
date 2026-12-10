import json
import os
import sqlite3
import unittest
from pathlib import Path

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import config, db, ingest, paths, query, rules, search
from log_first_memory.ingest import events_jsonl
from tests.test_cli import run_cli


S1 = events_jsonl.stored_session_id("helper-bot", "sess-one")
S2 = events_jsonl.stored_session_id("unknown", "sess-two")


def sid(session, agent="unknown"):
    return events_jsonl.stored_session_id(agent, session)


class EventsJsonlTest(TempHome):
    def setUp(self):
        super().setUp()
        self.dir = Path(self._tmp) / "drop"
        self.path = self.dir / "shop" / "session-log.jsonl"
        self.count = generate.write_events_file(self.path)
        self.conn = db.connect()
        self.addCleanup(self.conn.close)

    def events(self, session):
        return self.conn.execute(
            "SELECT * FROM events WHERE session_id=? ORDER BY seq", (session,)).fetchall()

    def append(self, *objs, raw=None):
        with open(self.path, "ab") as f:
            for o in objs:
                f.write(json.dumps(o).encode() + b"\n")
            if raw is not None:
                f.write(raw)

    def test_registered(self):
        self.assertIs(ingest.get("events-jsonl"), events_jsonl)
        self.assertEqual(events_jsonl.NAME, "events-jsonl")

    def test_ingest_two_sessions_with_all_fields(self):
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), self.count)
        one = self.events(S1)
        self.assertEqual([(e["kind"], e["speaker"], e["tool"]) for e in one], [
            ("user_text", "user", None), ("assistant_text", "agent", None),
            ("tool_use", "agent", "Shell"), ("tool_result", "tool", "Shell"),
            ("thinking", "agent", None), ("assistant_text", "agent", None)])
        self.assertEqual([e["sidechain"] for e in one], [0, 0, 0, 0, 0, 1])
        self.assertEqual(one[0]["ts"], "2026-02-01T09:00:00.000Z")
        self.assertEqual(one[0]["uuid"], f"{S1}/e1")
        self.assertEqual([e["seq"] for e in one], [1, 2, 3, 4, 5, 6])
        s = self.conn.execute("SELECT * FROM sessions WHERE id=?", (S1,)).fetchone()
        self.assertEqual((s["agent"], s["project"], s["cwd"], s["event_count"]),
                         ("helper-bot", "shop-api", generate.SHOP_CWD, 6))
        self.assertEqual(s["started_at"], "2026-02-01T09:00:00.000Z")
        self.assertEqual(s["ended_at"], "2026-02-01T09:00:09.000Z")

    def test_defaults(self):
        events_jsonl.ingest_file(self.conn, self.path)
        s = self.conn.execute("SELECT * FROM sessions WHERE id=?", (S2,)).fetchone()
        self.assertEqual((s["agent"], s["project"], s["cwd"]), ("unknown", "shop", None))
        two = self.events(S2)
        self.assertEqual(len(two), 2)
        self.assertTrue(all(e["ts"].endswith("Z") and e["sidechain"] == 0 for e in two))

    def test_reingest_is_idempotent(self):
        events_jsonl.ingest_file(self.conn, self.path)
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events").fetchone()[0],
                         self.count)

    def test_default_ids_survive_losing_the_offset(self):
        events_jsonl.ingest_file(self.conn, self.path)
        ids = [r[0] for r in self.conn.execute(
            "SELECT uuid FROM events WHERE session_id=? ORDER BY seq", (S2,))]
        self.assertEqual(len(set(ids)), 2)
        with self.conn:
            self.conn.execute("DELETE FROM ingest_state")
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events").fetchone()[0],
                         self.count)

    def test_resume_after_append_keeps_default_ids_stable(self):
        events_jsonl.ingest_file(self.conn, self.path)
        self.append({"session": "sess-two", "role": "user", "text": "Third line."})
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 1)
        two = self.events(S2)
        self.assertEqual([e["seq"] for e in two], [1, 2, 3])
        # the new line's default id is based on its byte offset
        with self.conn:
            self.conn.execute("DELETE FROM ingest_state")
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 0)

    def test_default_id_is_a_hash_of_path_and_line_start_offset(self):
        import hashlib
        self.path.write_text('{"session":"o","role":"user","text":"a"}\n'
                             '{"session":"o","role":"user","text":"b"}\n')
        events_jsonl.ingest_file(self.conn, self.path)
        first = len(b'{"session":"o","role":"user","text":"a"}\n')
        got = [r[0] for r in self.conn.execute(
            "SELECT uuid FROM events WHERE session_id=? ORDER BY seq", (sid("o"),))]
        self.assertEqual(got, [hashlib.sha1(f"{self.path}:{o}".encode()).hexdigest()
                               for o in (0, first)])

    def test_deeply_nested_line_is_skipped_not_fatal(self):
        self.append(raw=b"[" * 200000 + b"\n")
        res = events_jsonl.ingest_all(self.conn, root=self.dir)
        self.assertEqual((res["failed"], res["unclassified"]), (0, 1))

    def test_files_in_the_inbox_are_not_archived(self):
        inbox = Path(self.home) / "inbox" / "robo"
        inbox.mkdir(parents=True)
        (inbox / "s1.jsonl").write_text(
            json.dumps({"session": "s1", "role": "user", "text": "hi"}) + "\n")
        events_jsonl.ingest_all(self.conn, root=Path(self.home) / "inbox")
        self.assertEqual(list(paths.archive_dir().rglob("*.jsonl.gz")), [])
        events_jsonl.ingest_file(self.conn, self.path)
        self.assertEqual(len(list(paths.archive_dir().rglob("*.jsonl.gz"))), 1)

    def test_malformed_partial_and_invalid_lines_are_skipped_and_counted(self):
        events_jsonl.ingest_file(self.conn, self.path)
        good = {"session": "s3", "role": "user", "text": "kept"}
        with open(self.path, "ab") as f:
            f.write(b"not json at all\n")
            f.write(b"[1, 2]\n")
            f.write(b"\xff\xfe broken utf8\n")
            f.write(json.dumps({"session": "s3", "role": "robot", "text": "x"}).encode() + b"\n")
            f.write(json.dumps({"session": "s3", "role": "user", "text": 5}).encode() + b"\n")
            f.write(json.dumps({"session": "", "role": "user", "text": "x"}).encode() + b"\n")
            f.write(json.dumps({"role": "user", "text": "no session"}).encode() + b"\n")
            f.write(json.dumps({"session": "s3", "role": "user", "text": "x",
                                "kind": "weird"}).encode() + b"\n")
            f.write(json.dumps(good).encode() + b"\n")
            f.write(b'{"session": "s3", "role": "user", "text": "part')  # no newline
        res = events_jsonl.ingest_all(self.conn, root=self.dir)
        self.assertEqual(res["events"], 1)
        self.assertEqual(res["unclassified"], 8)
        self.assertEqual(res["failed"], 0)
        self.append(raw=b'ial"}\n')  # finish the partial line
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 1)

    def test_partial_last_line_is_ingested_once_complete(self):
        events_jsonl.ingest_file(self.conn, self.path)
        with open(self.path, "ab") as f:
            f.write(b'{"session": "s9", "role": "user", "text": "half')
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 0)
        with open(self.path, "ab") as f:
            f.write(b' done"}\n')
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 1)
        self.assertEqual(self.events(sid("s9"))[0]["text"], "half done")

    def test_ingest_all_scans_a_directory_recursively(self):
        other = self.dir / "deep" / "er" / "more.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"session": "deep", "role": "user", "text": "hi"}) + "\n")
        (self.dir / "ignored.txt").write_text("{}\n")
        res = events_jsonl.ingest_all(self.conn, root=self.dir)
        self.assertEqual((res["files"], res["events"]), (2, self.count + 1))

    def test_ingest_all_accepts_a_single_file_and_a_missing_path(self):
        self.assertEqual(events_jsonl.ingest_all(self.conn, root=self.path)["events"],
                         self.count)
        self.assertEqual(events_jsonl.ingest_all(self.conn, root=self.dir / "nope")["files"], 0)

    def test_search_and_read_return_the_events(self):
        events_jsonl.ingest_file(self.conn, self.path)
        hits, _ = search.search_with_notice("marmalade", None, True, False, None, None, 10)
        self.assertEqual(len(hits), 1)
        out = query.read_window(S1[:8], 1, 6)
        self.assertIn("marmalade-cache", out)
        self.assertIn("user/user_text", out)

    def test_agent_session_is_shown_by_describe(self):
        events_jsonl.ingest_file(self.conn, self.path)
        self.assertIn("helper-bot", query.describe())

    def test_rule_evidence_user_accepted_tool_refused(self):
        events_jsonl.ingest_file(self.conn, self.path)
        rid, status = rules.propose(self.conn, f"s:{S1[:8]}#1", text="Use marmalade-cache.")
        self.assertEqual(status, "candidate")
        for seq in (2, 4):  # agent reply, tool result
            with self.assertRaises(rules.RuleError):
                rules.propose(self.conn, f"s:{S1[:8]}#{seq}", text="x")

    def test_user_role_with_a_non_default_kind_is_not_evidence(self):
        self.append({"session": "s5", "role": "user", "kind": "tool_result", "text": "x"})
        events_jsonl.ingest_file(self.conn, self.path)
        with self.assertRaises(rules.RuleError):
            rules.propose(self.conn, f"s:{sid('s5')[:8]}#1", text="x")

    def test_hostile_text_does_not_raise(self):
        events_jsonl.ingest_file(self.conn, self.path)
        huge = "A" * (3 * 1024 * 1024)
        self.append({"session": "h", "role": "user", "text": "nul \x00 inside"},
                    {"session": "h", "role": "agent", "text": huge},
                    {"session": "h", "role": "user", "text": "\ud800 lone surrogate"},
                    {"session": "h", "role": "user", "text": "x", "ts": "garbage"},
                    {"session": "h", "role": "user", "text": "x", "id": {"a": 1},
                     "agent": 5, "tool": 7, "project": 3, "cwd": [], "sidechain": "yes"})
        res = events_jsonl.ingest_all(self.conn, root=self.dir)
        self.assertEqual(res["failed"], 0)
        evs = self.events(sid("h"))
        self.assertEqual(len(evs), 5)
        self.assertEqual(evs[1]["bulk"], 1)
        self.assertTrue(evs[3]["ts"].endswith("Z"))

    def test_archive_copy_is_written(self):
        events_jsonl.ingest_file(self.conn, self.path)
        self.assertTrue(list(paths.archive_dir().rglob("*.jsonl.gz")))


class SessionNamespaceTest(TempHome):
    def setUp(self):
        super().setUp()
        self.path = Path(self._tmp) / "drop" / "x.jsonl"
        self.path.parent.mkdir()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)

    def write(self, *objs):
        self.path.write_text("".join(json.dumps(o) + "\n" for o in objs))

    def test_slash_in_session_or_id_cannot_collide(self):
        self.write({"session": "a/b", "id": "c", "role": "user", "text": "one"},
                   {"session": "a", "id": "b/c", "role": "user", "text": "two"})
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 2)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sessions").fetchone()[0], 2)
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 0)
        self.write({"session": "a/b", "id": "c", "role": "user", "text": "one"},
                   {"session": "a", "id": "b/c", "role": "user", "text": "two"})
        with self.conn:
            self.conn.execute("DELETE FROM ingest_state")
        self.assertEqual(events_jsonl.ingest_file(self.conn, self.path), 0)

    def test_stored_id_shape(self):
        stored = events_jsonl.stored_session_id("bot", "my/odd session")
        self.assertRegex(stored, r"^[0-9a-f]{8}\.my_odd_session$")
        self.assertNotEqual(stored, events_jsonl.stored_session_id("other", "my/odd session"))


class SourcesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.drop = Path(self._tmp) / "drop"
        generate.write_events_file(self.drop / "a.jsonl")
        self.conn = db.connect()
        self.addCleanup(self.conn.close)

    def write_config(self, cfg):
        (Path(self.home) / "config.json").write_text(json.dumps(cfg))

    def count(self):
        return self.conn.execute("SELECT count(*) FROM events").fetchone()[0]

    def test_default_sources(self):
        self.assertEqual(config.load()["sources"], [{"format": "claude-code"}])

    def test_default_config_ingests_claude_only(self):
        generate.write_corpus(Path(self.claude_dir))
        res = ingest.ingest_all_sources(self.conn)
        self.assertGreater(res["events"], 0)
        agents = {r[0] for r in self.conn.execute("SELECT agent FROM sessions")}
        self.assertEqual(agents, {"claude-code"})

    def test_configured_sources_all_ingested(self):
        generate.write_corpus(Path(self.claude_dir))
        self.write_config({"sources": [{"format": "claude-code"},
                                       {"format": "events-jsonl", "path": str(self.drop)}]})
        ingest.ingest_all_sources(self.conn)
        agents = {r[0] for r in self.conn.execute("SELECT agent FROM sessions")}
        self.assertEqual(agents, {"claude-code", "helper-bot", "unknown"})

    def test_failing_source_does_not_stop_the_others(self):
        self.write_config({"sources": [{"format": "no-such-format", "path": "x"},
                                       {"format": "events-jsonl"},  # path is required
                                       "garbage",
                                       {"format": "events-jsonl", "path": str(self.drop)}]})
        res = ingest.ingest_all_sources(self.conn)
        self.assertEqual(res["events"], 8)
        self.assertEqual(res["failed"], 2)

    def test_transcripts_env_overrides_only_claude_root(self):
        other = Path(self._tmp) / "other"
        generate.write_corpus(other)
        os.environ["LOG_FIRST_MEMORY_TRANSCRIPTS"] = str(other / "projects")
        self.write_config({"sources": [{"format": "claude-code", "path": "/nowhere"},
                                       {"format": "events-jsonl", "path": str(self.drop)}]})
        ingest.ingest_all_sources(self.conn)
        projects = {r[0] for r in self.conn.execute("SELECT project FROM sessions")}
        self.assertIn(generate._slug(generate.SHOP_CWD), projects)
        self.assertIn("drop", projects)

    def test_inbox_is_always_a_source_when_it_exists(self):
        inbox = Path(self.home) / "inbox" / "robo"
        inbox.mkdir(parents=True)
        (inbox / "s1.jsonl").write_text(
            json.dumps({"session": "s1", "role": "user", "text": "hello inbox"}) + "\n")
        res = ingest.ingest_all_sources(self.conn)
        self.assertEqual(res["events"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT project FROM sessions WHERE id=?", (sid("s1"),)).fetchone()[0], "robo")

    def test_inbox_not_scanned_twice_when_configured(self):
        inbox = Path(self.home) / "inbox"
        inbox.mkdir()
        (inbox / "s1.jsonl").write_text(
            json.dumps({"session": "s1", "role": "user", "text": "once"}) + "\n")
        self.write_config({"sources": [{"format": "events-jsonl", "path": str(inbox)}]})
        self.assertEqual(ingest.ingest_all_sources(self.conn)["files"], 1)

    def test_format_filter(self):
        self.write_config({"sources": [{"format": "claude-code"},
                                       {"format": "events-jsonl", "path": str(self.drop)}]})
        generate.write_corpus(Path(self.claude_dir))
        ingest.ingest_all_sources(self.conn, format="events-jsonl")
        agents = {r[0] for r in self.conn.execute("SELECT agent FROM sessions")}
        self.assertNotIn("claude-code", agents)

    def test_sources_survive_a_malformed_value(self):
        self.write_config({"sources": "claude-code"})
        self.assertEqual(config.load()["sources"], [{"format": "claude-code"}])


class SourcesCliTest(TempHome):
    def setUp(self):
        super().setUp()
        self.drop = Path(self._tmp) / "drop"
        generate.write_events_file(self.drop / "a.jsonl")

    def events(self):
        conn = db.connect()
        try:
            return conn.execute("SELECT count(*) FROM events").fetchone()[0]
        finally:
            conn.close()

    def test_ingest_format_and_path_directory(self):
        code, out, err = run_cli("ingest", "--format", "events-jsonl", "--path", str(self.drop))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("ingested 8 events from 1 files", out)
        self.assertEqual(self.events(), 8)

    def test_ingest_format_and_path_file(self):
        code, out, _ = run_cli("ingest", "--format", "events-jsonl", "--path",
                               str(self.drop / "a.jsonl"))
        self.assertEqual((code, out.strip()), (0, "ingested 8 events"))

    def test_ingest_path_alone_means_claude_code(self):
        generate.write_corpus(Path(self.claude_dir))
        path = generate.write_corpus(Path(self._tmp) / "c")["resumed"]["path"]
        code, out, _ = run_cli("ingest", "--path", str(path))
        self.assertEqual((code, out.strip()), (0, "ingested 4 events"))

    def test_ingest_unknown_format_is_an_error(self):
        code, _, err = run_cli("ingest", "--format", "nope", "--path", str(self.drop))
        self.assertEqual(code, 2)
        self.assertIn("unknown format", err)

    def test_ingest_missing_path_is_an_error(self):
        code, _, err = run_cli("ingest", "--format", "events-jsonl", "--path",
                               str(self.drop / "nope"))
        self.assertEqual(code, 2)
        self.assertIn("no such path", err)

    def test_ingest_without_path_uses_configured_sources(self):
        paths.home()
        (Path(self.home) / "config.json").write_text(json.dumps(
            {"sources": [{"format": "events-jsonl", "path": str(self.drop)}]}))
        code, out, _ = run_cli("ingest")
        self.assertEqual(code, 0)
        self.assertIn("ingested 8 events", out)

    def test_init_creates_the_inbox_private_and_ingests_sources(self):
        from log_first_memory import doctor
        import contextlib
        import io
        (Path(self.home)).mkdir(parents=True, exist_ok=True)
        (Path(self.home) / "config.json").write_text(json.dumps(
            {"sources": [{"format": "events-jsonl", "path": str(self.drop)}]}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.init(), 0)
        inbox = Path(self.home) / "inbox"
        self.assertEqual(os.stat(inbox).st_mode & 0o777, 0o700)
        self.assertEqual(self.events(), 8)

    def test_session_start_catches_up_every_source(self):
        from unittest import mock
        from log_first_memory import dream, hooks
        paths.home()
        (Path(self.home) / "config.json").write_text(json.dumps(
            {"sources": [{"format": "events-jsonl", "path": str(self.drop)}]}))
        db.connect().close()
        with mock.patch.object(dream, "spawn_detached"):
            hooks.session_start({"cwd": generate.SHOP_CWD})
        self.assertEqual(self.events(), 8)


if __name__ == "__main__":
    unittest.main()
