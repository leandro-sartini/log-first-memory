import json
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import cli, db, refs, search
from log_first_memory.ingest import claude_code


class SearchTest(TempHome):
    def setUp(self):
        super().setUp()
        self.corpus = generate.write_corpus(Path(self.claude_dir))
        conn = db.connect()
        claude_code.ingest_all(conn)
        conn.close()
        os.environ["CLAUDE_CODE_SESSION_ID"] = self.corpus["basic"]["session_id"]

    def test_finds_and_points(self):
        hits = search.search("health endpoint")
        self.assertEqual((hits[0].session_id, hits[0].seq),
                         (self.corpus["basic"]["session_id"], 1))
        out = search.format_hits(hits)
        self.assertTrue(out.startswith(refs.format_ref(hits[0].session_id, 1) + "  "))
        self.assertNotIn("\n", hits[0].snippet)

    def test_default_excludes_bulk(self):
        self.assertEqual(search.search(generate.BULK_PHRASE.split("-")[0]), [])

    def test_all_includes_bulk(self):
        # The corpus glues the marker to the next word ("...markerThe"), so only
        # its first token is searchable on its own.
        word = generate.BULK_PHRASE.split("-")[0]
        self.assertEqual(search.search(word), [])
        hits = search.search(word, include_bulk=True)
        self.assertEqual(hits[0].session_id, self.corpus["bulk"]["session_id"])
        self.assertLessEqual(len(hits[0].snippet), 200)

    def test_project_scope_and_fallback(self):
        hits, notice = search.search_with_notice(generate.OTHER_PHRASE)
        self.assertEqual(hits[0].session_id, self.corpus["other_project"]["session_id"])
        self.assertEqual(notice, "no matches in this project; showing all projects")
        self.assertTrue(search.format_hits(hits, notice).startswith(notice + "\n"))
        self.assertEqual(search.search(generate.OTHER_PHRASE, all_projects=True)[0].seq, 1)

    def test_speaker_filter(self):
        hits = search.search("staging")
        self.assertGreater(len({h.speaker for h in hits}), 1)
        only = search.search("staging", speaker="user")
        self.assertTrue(only and all(h.speaker == "user" for h in only))

    def test_since(self):
        self.assertEqual(search.search("staging-west", since="2030-01-01"), [])
        self.assertTrue(search.search("staging-west", since="2026-01-01"))

    def test_ranking(self):
        b = -5.0
        self.assertGreater(search.score(b, 1, "user"), search.score(b, 1, "agent"))
        self.assertGreater(search.score(b, 1, "agent"), search.score(b, 1, "tool"))
        self.assertGreater(search.score(b, 1, "user"), search.score(b, 400, "user"))

    def test_ranking_end_to_end(self):
        sid = "9999cccc-0000-4000-8000-000000000009"
        rows = [
            generate.row("assistant", [{"type": "text", "text": "quokka rule noted"}],
                         uuid="r-1", sessionId=sid, timestamp="2026-01-01T10:00:00.000Z"),
            generate.row("user", "quokka rule noted", uuid="r-2", sessionId=sid,
                         timestamp="2026-01-02T10:00:00.000Z"),
        ]
        d = Path(self.claude_dir) / "projects" / "extra"
        d.mkdir(parents=True)
        path = d / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        conn = db.connect()
        claude_code.ingest_file(conn, path)
        conn.close()
        hits = search.search("quokka", all_projects=True)
        self.assertEqual([h.speaker for h in hits], ["user", "agent"])

    def test_superseded_marker(self):
        old = self.corpus["contradiction_old"]["session_id"]
        new = self.corpus["contradiction_new"]["session_id"]
        conn = db.connect()
        with conn:
            conn.execute("INSERT INTO supersessions VALUES(?,?,?,?,?,?)",
                         (old, 1, new, 1, "target changed", "2026-02-01T00:00:00Z"))
        conn.close()
        hits = search.search("deploy target staging-east")
        marked = [h for h in hits if h.session_id == old and h.seq == 1]
        self.assertEqual(marked[0].superseded_by, f"{refs.format_ref(new, 1)}: target changed")
        self.assertIn("superseded by s:dddd0004#1: target changed", search.format_hits(hits))

    def test_hostile_input(self):
        for text in ["don't", "s:4f2a", "foo-bar", '"unbalanced', "AND", "NEAR(", "*",
                     '""', "", "a\x00b", "\x00", "a\x07b\x1f"]:
            self.assertIsInstance(search.search(text), list, text)

    def test_partial_match_fallback(self):
        query = "shop api deploy target environment"
        hits, notice = search.search_with_notice(query)
        self.assertEqual(notice, "no event has all the words; showing partial matches")
        self.assertTrue(any("deploy target" in h.snippet for h in hits))
        self.assertTrue(search.format_hits(hits, notice).startswith(notice + "\n"))

    def test_partial_and_widened_notices_are_both_shown(self):
        hits, notice = search.search_with_notice(f"{generate.OTHER_PHRASE} nonexistentword")
        self.assertTrue(hits)
        self.assertEqual(notice.splitlines(), [search.PARTIAL_NOTICE, search.FALLBACK_NOTICE])
        self.assertTrue(search.format_hits(hits, notice).startswith(notice + "\n"))

    def test_no_notice_when_all_words_match(self):
        hits, notice = search.search_with_notice("deploy target")
        self.assertTrue(hits)
        self.assertIsNone(notice)

    def test_single_token_does_not_retry(self):
        hits, notice = search.search_with_notice("nonexistentword")
        self.assertEqual((hits, notice), ([], None))

    def test_to_match_any(self):
        self.assertEqual(search.to_match_any('a "b" c'), '"a" OR "b" OR "c"')
        self.assertEqual(search.to_match_any(""), "")

    def test_hostile_input_through_or_path(self):
        for text in ["don't x", "s:4f2a y", "foo-bar baz", '"unbalanced z', "AND OR", "NEAR( x",
                     "* *", 'a ""', "a\x00b c", "a\x07b\x1f d"]:
            self.assertIsInstance(search.search(text), list, text)

    def add_user_statement(self, sid, ts, text):
        row = generate.row("user", text, uuid=f"{sid[:4]}-1", sessionId=sid, timestamp=ts,
                           cwd=generate.SHOP_CWD)
        d = Path(self.claude_dir) / "projects" / "extra"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{sid}.jsonl"
        path.write_text(json.dumps(row) + "\n")
        conn = db.connect()
        claude_code.ingest_file(conn, path)
        conn.close()

    def test_recency_relative_to_newest_match(self):
        # Near-equal matches: the older one is a touch shorter, so bm25 slightly favours it.
        # Measured from now (a year on) recency cannot separate them; measured from the
        # newest match it can.
        text = "quokka deploy target is fixed"
        old = "aaaa0010-0000-4000-8000-000000000010"
        new = "bbbb0011-0000-4000-8000-000000000011"
        self.add_user_statement(old, "2026-01-05T10:00:00.000Z", text)
        self.add_user_statement(new, "2026-01-15T10:00:00.000Z", text + " now")
        later = datetime(2027, 1, 20, tzinfo=timezone.utc)
        with mock.patch.object(search, "datetime") as fake:
            fake.now.return_value = later
            fake.strptime = datetime.strptime
            hits = search.search("quokka deploy target", all_projects=True)
        self.assertEqual([h.session_id for h in hits], [new, old])

    def test_summary_prints_once_under_first_hit(self):
        sid = self.corpus["basic"]["session_id"]
        conn = db.connect()
        with conn:
            conn.execute("INSERT INTO summaries VALUES(?,?,?)",
                         (sid, "Added a health endpoint.", "2026-02-01T00:00:00Z"))
        conn.close()
        hits = [h for h in search.search("add") if h.session_id == sid]
        self.assertGreater(len(hits), 1)
        lines = search.format_hits(hits).split("\n")
        self.assertEqual(lines.count("    summary: Added a health endpoint."), 1)
        self.assertEqual(lines[1], "    summary: Added a health endpoint.")

    def test_logs_access(self):
        search.search("health")
        conn = db.connect()
        row = conn.execute("SELECT tool, used FROM access_log").fetchone()
        conn.close()
        self.assertEqual((row["tool"], row["used"]), ("search", 0))

    def test_cli_not_initialised(self):
        os.environ["LOG_FIRST_MEMORY_HOME"] = str(Path(self.home) / "empty")
        self.assertEqual(cli.main(["search", "x"]), 2)
