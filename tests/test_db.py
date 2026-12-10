import json
import os
import sqlite3
import threading
import unittest

from pathlib import Path

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import config, db, paths
from log_first_memory.ingest import claude_code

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

    def test_wal_sidecars_not_world_readable(self):
        conn = db.connect()
        self.addCleanup(conn.close)
        db.set_meta(conn, "a", "b")
        sidecars = [paths.db_path().with_name("memory.db" + s) for s in ("-wal", "-shm")]
        self.assertTrue(sidecars[0].exists())
        for f in sidecars:
            if f.exists():
                self.assertEqual(os.stat(f).st_mode & 0o077, 0, f.name)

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


class MigrationRaceTest(TempHome):
    OLD = ("CREATE TABLE sessions(id TEXT PRIMARY KEY, project TEXT, cwd TEXT, "
           "started_at TEXT, ended_at TEXT, event_count INTEGER, source_path TEXT, "
           "is_dreamer INTEGER DEFAULT 0)")

    def test_eight_processes_opening_an_old_database(self):
        for _ in range(5):
            os.makedirs(self.home, exist_ok=True)
            path = paths.db_path()
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(f"{path}{suffix}"):
                    os.unlink(f"{path}{suffix}")
            old = sqlite3.connect(path)
            old.execute("PRAGMA journal_mode=WAL")  # databases from earlier versions are WAL
            old.execute(self.OLD)
            old.commit()
            old.close()
            errors, barrier = [], threading.Barrier(8)

            def work():
                try:
                    barrier.wait()
                    db.connect().close()
                except Exception as e:  # noqa: BLE001
                    errors.append(repr(e))

            threads = [threading.Thread(target=work) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            conn = db.connect()
            cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
            conn.close()
            self.assertEqual(cols.count("agent"), 1)

    def test_duplicate_column_error_is_ignored(self):
        conn = db.connect()
        real = conn.execute
        calls = []

        class Wrap:
            def __getattr__(self, n):
                return getattr(conn, n)

            def execute(self, sql, *a):
                if sql.startswith("PRAGMA table_info"):
                    calls.append(1)
                    if len(calls) <= 1:  # the quick check outside the lock sees nothing
                        return real("SELECT 0, 'id' WHERE 0")
                return real(sql, *a)

        db._migrate(Wrap())  # the column exists; the ALTER would say "duplicate column"
        conn.close()


class ConfigTest(TempHome):
    def test_defaults_without_file(self):
        self.assertEqual(config.load(), config.DEFAULTS)

    def test_dreamer_command_is_confined(self):
        self.assertEqual(config.DEFAULTS["dreamer_cmd"], [
            "claude", "-p", "--model", "haiku", "--no-session-persistence",
            "--tools", "Bash", "--allowedTools", "Bash(recall *)",
            "--disallowedTools", "Agent", "mcp__*", "--permission-mode", "dontAsk",
            "--max-turns", "120"])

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

    def test_transcripts_env_override_wins(self):
        override = os.path.join(self._tmp, "elsewhere")
        os.environ["LOG_FIRST_MEMORY_TRANSCRIPTS"] = override
        self.assertEqual(paths.transcripts_root(), Path(override))

    def test_transcripts_env_empty_is_ignored(self):
        os.environ["LOG_FIRST_MEMORY_TRANSCRIPTS"] = ""
        self.assertEqual(str(paths.transcripts_root()), os.path.join(self.claude_dir, "projects"))

    def test_transcripts_env_expands_tilde(self):
        os.environ["LOG_FIRST_MEMORY_TRANSCRIPTS"] = "~/some-projects"
        self.assertEqual(paths.transcripts_root(), Path.home() / "some-projects")

    def test_ingest_all_reads_the_override(self):
        generate.write_corpus(Path(self._tmp) / "other")
        os.environ["LOG_FIRST_MEMORY_TRANSCRIPTS"] = os.path.join(self._tmp, "other", "projects")
        conn = db.connect()
        try:
            stats = claude_code.ingest_all(conn)
        finally:
            conn.close()
        self.assertGreater(stats["files"], 0)


if __name__ == "__main__":
    unittest.main()
