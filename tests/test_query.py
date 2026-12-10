import json
import os
import sqlite3
from pathlib import Path

from tests.helpers import TempHome
from fixtures import generate
from lossless_memory import db, query
from lossless_memory.ingest import claude_code


class QueryTest(TempHome):
    def setUp(self):
        super().setUp()
        self.corpus = generate.write_corpus(Path(self.claude_dir))
        conn = db.connect()
        claude_code.ingest_all(conn)
        conn.close()
        self.basic = self.corpus["basic"]["session_id"]

    def one(self, sql, *args):
        conn = db.connect()
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def test_read_verbatim(self):
        out = query.read_window(self.basic[:8], 1, 10)
        self.assertIn("#1 ", out)
        self.assertIn("How do I add a health endpoint to the shop api?", out)
        self.assertIn("The router has no routes yet.", out)
        self.assertIn("agent/tool_use Read", out)
        self.assertIn(json.dumps({"file_path": "app/router.py"}), out)
        self.assertIn("Caveat: injected by the harness.", out)

    def test_read_logs_use(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "caller-123"
        query.read_window(self.basic[:8], 2, 4)
        rows = self.one("SELECT * FROM access_log")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["tool"], r["used"], r["hit_session_id"], r["seq_from"],
                          r["seq_to"], r["session_id_caller"]),
                         ("read", 1, self.basic, 2, 4, "caller-123"))

    def test_read_cap(self):
        sid = "9999cccc-0000-4000-8000-000000000009"
        rows = [generate.row("user", f"message number {i}", uuid=f"u-{i}", sessionId=sid)
                for i in range(200)]
        d = Path(self.claude_dir) / "projects" / "extra"
        d.mkdir(parents=True)
        path = d / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        conn = db.connect()
        claude_code.ingest_file(conn, path)
        conn.close()
        out = query.read_window(sid[:8], 1, 200)
        self.assertEqual(out.count("\n#") + out.startswith("#"), 60)
        self.assertIn("… truncated at 60 events; continue from 61", out)
        r = self.one("SELECT * FROM access_log")[0]
        self.assertEqual((r["seq_from"], r["seq_to"]), (1, 60))

    def test_sql_select(self):
        n = self.one("SELECT count(*) FROM events")[0][0]
        out = query.run_sql("SELECT count(*) FROM events")
        self.assertEqual(out.splitlines(), ["count(*)", str(n)])
        r = self.one("SELECT * FROM access_log")[0]
        self.assertEqual((r["tool"], r["hit_session_id"], r["used"]), ("sql", None, 0))

    def test_sql_match_query_works(self):
        out = query.run_sql(
            "SELECT rowid FROM events_fts WHERE events_fts MATCH 'router'")
        self.assertFalse(out.startswith(query.ERROR_PREFIX), out)
        self.assertGreater(len(out.splitlines()), 1)
        out = query.run_sql(
            "SELECT e.seq FROM events e JOIN events_fts_all f ON f.rowid=e.id "
            "WHERE events_fts_all MATCH 'zephyrquartz'")
        self.assertFalse(out.startswith(query.ERROR_PREFIX), out)

    def test_sql_rejects_writes(self):
        before = self.one("SELECT count(*) FROM events")[0][0]
        for stmt in ["DELETE FROM events", "UPDATE cache SET text='x'",
                     "INSERT INTO meta VALUES('a','b')", "DROP TABLE events",
                     "ATTACH DATABASE '/tmp/x' AS x", "PRAGMA journal_mode=DELETE",
                     "SELECT 1; DELETE FROM events"]:
            with self.subTest(stmt=stmt):
                self.assertTrue(query.run_sql(stmt).startswith(query.ERROR_PREFIX))
        self.assertEqual(self.one("SELECT count(*) FROM events")[0][0], before)

    def test_sql_caps(self):
        out = query.run_sql("SELECT * FROM events")
        self.assertLess(len(out), 20000)
        self.assertRegex(out.splitlines()[-1], r"^… truncated \(\d+ more rows\)$")

    def test_sql_row_cap(self):
        out = query.run_sql("SELECT id FROM events")
        total = self.one("SELECT count(*) FROM events")[0][0]
        self.assertGreater(total, 0)
        self.assertNotIn("truncated", out)

    def test_dreamer_lookups_not_logged(self):
        os.environ["LOSSLESS_MEMORY_DREAMER"] = "1"
        query.read_window(self.basic[:8], 1, 3)
        query.run_sql("SELECT 1")
        self.assertEqual(self.one("SELECT count(*) FROM access_log")[0][0], 0)

    def test_describe(self):
        out = query.describe()
        self.assertIn("events (", out)
        self.assertIn("columns: id, session_id, seq", out)
        self.assertIn("date range: 2026-01-05", out)
        self.assertIn("s:<first 8 chars of session id>#<seq>", out)
        self.assertNotIn("events_fts_data", out)
        for line in out.splitlines():
            if line.strip().startswith("sample:"):
                self.assertNotIn("zephyrquartz-bulk-marker" * 2, line)
