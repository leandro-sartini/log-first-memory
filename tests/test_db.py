import json
import os
import sqlite3
import threading
import unittest

from tests.helpers import TempHome
from log_first_memory import config, db, paths

TABLES = ["sessions", "events", "ingest_state", "events_fts", "events_fts_all",
          "summaries", "access_log", "supersessions", "cache", "cache_touch", "meta"]


class DbTest(TempHome):
    def test_schema_created(self):
        conn = db.connect()
        try:
            names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}
        finally:
            conn.close()
        for t in TABLES:
            self.assertIn(t, names)

    def test_permissions(self):
        db.connect().close()
        self.assertEqual(os.stat(paths.home()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(paths.db_path()).st_mode & 0o777, 0o600)

    def test_readonly_rejects_write(self):
        db.connect().close()
        conn = db.connect(readonly=True)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO meta VALUES('a','b')")
        finally:
            conn.close()

    def test_meta_roundtrip(self):
        conn = db.connect()
        try:
            self.assertIsNone(db.get_meta(conn, "k"))
            self.assertEqual(db.get_meta(conn, "k", "d"), "d")
            db.set_meta(conn, "k", "v1")
            db.set_meta(conn, "k", "v2")
            self.assertEqual(db.get_meta(conn, "k"), "v2")
        finally:
            conn.close()

    def test_fts5_available(self):
        self.assertTrue(db.FTS5_AVAILABLE())

    def test_concurrent_writers(self):
        db.connect().close()
        errors = []

        def work(prefix):
            try:
                conn = db.connect()
                try:
                    for i in range(200):
                        with conn:
                            conn.execute("INSERT INTO meta VALUES(?, 'x')", (f"{prefix}{i}",))
                finally:
                    conn.close()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work, args=(p,)) for p in "ab"]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        conn = db.connect(readonly=True)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0], 400)
        finally:
            conn.close()


class ConfigTest(TempHome):
    def test_defaults_without_file(self):
        self.assertEqual(config.load(), config.DEFAULTS)

    def test_config_overlay(self):
        with open(paths.config_path(), "w") as f:
            json.dump({"budget_lines": 10, "junk": 1}, f)
        cfg = config.load()
        self.assertEqual(cfg["budget_lines"], 10)
        self.assertEqual(cfg["promote_reads"], 3)
        self.assertNotIn("junk", cfg)

    def test_unreadable_file_falls_back(self):
        with open(paths.config_path(), "w") as f:
            f.write("{not json")
        self.assertEqual(config.load(), config.DEFAULTS)


class PathsTest(TempHome):
    def test_project_slug(self):
        self.assertEqual(paths.project_slug("/Users/ana/My Proj.v2"), "-Users-ana-My-Proj-v2")

    def test_transcripts_root(self):
        self.assertEqual(str(paths.transcripts_root()), os.path.join(self.claude_dir, "projects"))
        del os.environ["CLAUDE_CONFIG_DIR"]
        self.assertEqual(paths.transcripts_root(), paths.Path.home() / ".claude" / "projects")


if __name__ == "__main__":
    unittest.main()
