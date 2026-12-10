import sqlite3
import unittest
from pathlib import Path

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import db, ingest, paths, query
from log_first_memory.ingest import claude_code


class RegistryTest(TempHome):
    def test_claude_code_is_registered(self):
        self.assertIs(ingest.ADAPTERS["claude-code"], claude_code)
        self.assertIs(ingest.get("claude-code"), claude_code)

    def test_every_adapter_has_the_interface(self):
        for name, mod in ingest.ADAPTERS.items():
            with self.subTest(name=name):
                self.assertEqual(mod.NAME, name)
                self.assertTrue(callable(mod.ingest_file))
                self.assertTrue(callable(mod.ingest_all))

    def test_unknown_format_names_the_known_ones(self):
        with self.assertRaises(ValueError) as cm:
            ingest.get("nope")
        self.assertIn("claude-code", str(cm.exception))

    def test_claude_sessions_record_their_agent(self):
        generate.write_corpus(Path(self.claude_dir))
        conn = db.connect()
        self.addCleanup(conn.close)
        ingest.get("claude-code").ingest_all(conn)
        agents = {r[0] for r in conn.execute("SELECT agent FROM sessions")}
        self.assertEqual(agents, {"claude-code"})

    def test_describe_shows_the_agent_column(self):
        db.connect().close()
        self.assertIn("agent", query.describe())

    def test_old_database_is_migrated_in_place(self):
        old = sqlite3.connect(paths.db_path())
        old.executescript(
            "CREATE TABLE sessions(id TEXT PRIMARY KEY, project TEXT, cwd TEXT, "
            "started_at TEXT, ended_at TEXT, event_count INTEGER, source_path TEXT, "
            "is_dreamer INTEGER DEFAULT 0);"
            "INSERT INTO sessions(id, project) VALUES('old-1', 'p');")
        old.commit()
        old.close()
        conn = db.connect()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT agent FROM sessions").fetchone()[0],
                         "claude-code")
        db.connect().close()  # idempotent
        self.assertEqual(conn.execute("SELECT count(*) FROM sessions").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
