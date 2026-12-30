import gzip
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

from fixtures import generate
from log_first_memory import db, paths
from log_first_memory.ingest import claude_code
from tests.helpers import TempHome


class IngestTest(TempHome):
    def setUp(self):
        super().setUp()
        self.root = Path(self.claude_dir)
        self.corpus = generate.write_corpus(self.root)
        self.conn = db.connect()
        self.addCleanup(self.conn.close)

    def ingest_all(self):
        return claude_code.ingest_all(self.conn)

    def events(self, name):
        sid = self.corpus[name]["session_id"]
        return self.conn.execute(
            "SELECT * FROM events WHERE session_id=? ORDER BY seq", (sid,)
        ).fetchall()

    def append(self, name, *rows):
        with open(self.corpus[name]["path"], "a", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)

    def test_counts_and_kinds(self):
        self.ingest_all()
        evs = self.events("basic")
        self.assertEqual(
            [(e["kind"], e["speaker"], e["tool"]) for e in evs], generate.BASIC_EXPECTED
        )
        self.assertEqual([e["seq"] for e in evs], list(range(1, len(evs) + 1)))
        s = self.conn.execute(
            "SELECT * FROM sessions WHERE id=?", (self.corpus["basic"]["session_id"],)
        ).fetchone()
        self.assertEqual(s["event_count"], len(evs))
        self.assertEqual(s["cwd"], generate.SHOP_CWD)
        self.assertEqual(s["project"], self.corpus["basic"]["project"])
        self.assertEqual(s["started_at"], evs[0]["ts"])
        self.assertEqual(s["ended_at"], evs[-1]["ts"])
        self.assertEqual(evs[3]["text"], json.dumps({"file_path": "app/router.py"}))
        self.assertEqual(evs[-1]["text"], "ok")

    def test_tool_result_is_not_user(self):
        self.ingest_all()
        rows = self.conn.execute(
            "SELECT speaker FROM events WHERE kind='tool_result'"
        ).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["speaker"] != "user" for r in rows))

    def test_meta_user_row_is_not_user(self):
        self.ingest_all()
        e = self.conn.execute(
            "SELECT * FROM events WHERE text LIKE 'Caveat:%'"
        ).fetchone()
        self.assertEqual((e["kind"], e["speaker"]), ("user_text", "tool"))

    def test_skips_unknown_types(self):
        res = self.ingest_all()
        self.assertEqual(res["unclassified"], 1)
        self.assertEqual(res["files"], len(self.corpus))
        self.assertGreater(res["events"], 0)

    def test_idempotent(self):
        self.ingest_all()
        before = self.conn.execute("SELECT count(*) FROM events").fetchone()[0]
        res = self.ingest_all()
        self.assertEqual(res["events"], 0)
        self.assertEqual(
            self.conn.execute("SELECT count(*) FROM events").fetchone()[0], before
        )

    def test_resume_appends(self):
        self.ingest_all()
        sid = self.corpus["resumed"]["session_id"]
        before = self.events("resumed")
        s0 = self.conn.execute(
            "SELECT ended_at FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.append(
            "resumed",
            generate.row(
                "user",
                "One more thing.",
                uuid="r-1",
                sessionId=sid,
                timestamp="2026-02-01T00:00:00.000Z",
            ),
            generate.row(
                "assistant",
                [{"type": "text", "text": "Sure."}],
                uuid="r-2",
                sessionId=sid,
                timestamp="2026-02-01T00:00:10.000Z",
            ),
        )
        self.assertEqual(
            claude_code.ingest_file(self.conn, self.corpus["resumed"]["path"]), 2
        )
        after = self.events("resumed")
        self.assertEqual(
            [e["seq"] for e in after[-2:]],
            [before[-1]["seq"] + 1, before[-1]["seq"] + 2],
        )
        s1 = self.conn.execute(
            "SELECT ended_at, event_count FROM sessions WHERE id=?", (sid,)
        ).fetchone()
        self.assertGreater(s1["ended_at"], s0["ended_at"])
        self.assertEqual(s1["ended_at"], "2026-02-01T00:00:10.000Z")
        self.assertEqual(s1["event_count"], len(after))

    def test_partial_last_line(self):
        self.ingest_all()
        path = self.corpus["resumed"]["path"]
        sid = self.corpus["resumed"]["session_id"]
        size = os.path.getsize(path)
        line = (
            json.dumps(
                generate.row(
                    "user",
                    "Half written.",
                    uuid="p-1",
                    sessionId=sid,
                    timestamp="2026-02-02T00:00:00.000Z",
                )
            )
            + "\n"
        )
        half = len(line) // 2
        with open(path, "ab") as f:
            f.write(line[:half].encode())
        self.assertEqual(claude_code.ingest_file(self.conn, path), 0)
        off = self.conn.execute(
            "SELECT byte_offset FROM ingest_state WHERE source_path=?", (str(path),)
        ).fetchone()[0]
        self.assertEqual(off, size)
        with open(path, "ab") as f:
            f.write(line[half:].encode())
        self.assertEqual(claude_code.ingest_file(self.conn, path), 1)
        self.assertEqual(self.events("resumed")[-1]["text"], "Half written.")

    def test_deeply_nested_line_is_skipped_not_fatal(self):
        self.ingest_all()
        path = self.corpus["resumed"]["path"]
        with open(path, "ab") as f:
            f.write(b"[" * 200000 + b"\n")
        self.assertEqual(claude_code.ingest_file(self.conn, path), 0)

    def test_bulk_flag_and_fts(self):
        self.ingest_all()
        e = self.conn.execute(
            "SELECT * FROM events WHERE kind='tool_result' AND text LIKE ?",
            (f"%{generate.BULK_PHRASE}%",),
        ).fetchone()
        self.assertGreater(len(e["text"]), 5 * 1000 * 1000)
        self.assertEqual(e["bulk"], 1)
        q = "SELECT rowid FROM {} WHERE {} MATCH ?"
        phrase = '"zephyrquartz"'
        self.assertEqual(
            self.conn.execute(
                q.format("events_fts", "events_fts"), (phrase,)
            ).fetchall(),
            [],
        )
        hit = self.conn.execute(
            q.format("events_fts_all", "events_fts_all"), (phrase,)
        ).fetchall()
        self.assertEqual([r[0] for r in hit], [e["id"]])
        normal = self.conn.execute(
            q.format("events_fts", "events_fts"), ('"health"',)
        ).fetchall()
        self.assertTrue(normal)

    def test_known_bookkeeping_rows_are_not_unclassified(self):
        self.ingest_all()
        self.append(
            "resumed",
            *[
                generate.row(t, {"x": 1}, uuid=f"bk-{t}")
                for t in ("api-request-blob", "queue-operation")
            ],
        )
        self.assertEqual(self.ingest_all()["unclassified"], 0)

    def test_archive_uses_compresslevel_6(self):
        self.ingest_all()
        c = self.corpus["basic"]
        gz = paths.archive_dir() / c["project"] / f"{c['session_id']}.jsonl.gz"
        self.assertEqual(
            gz.read_bytes()[8], 0
        )  # gzip XFL: 0 for levels 3 to 8, 2 for level 9

    def test_dreamer_folder_skipped(self):
        slug = paths.project_slug(str(paths.dreamer_cwd()))
        d = self.root / "projects" / slug
        d.mkdir(parents=True)
        sid = "9999dddd-0000-4000-8000-000000000009"
        (d / f"{sid}.jsonl").write_text(
            json.dumps(generate.row("user", "dream", sessionId=sid)) + "\n"
        )
        self.ingest_all()
        self.assertIsNone(
            self.conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        )

    def test_archive_copy(self):
        self.ingest_all()
        c = self.corpus["basic"]
        gz = paths.archive_dir() / c["project"] / f"{c['session_id']}.jsonl.gz"
        self.assertTrue(gz.exists())
        with gzip.open(gz, "rb") as f:
            self.assertEqual(f.read(), Path(c["path"]).read_bytes())

    def test_symlinked_project_folder_is_archived_once(self):
        c = self.corpus["basic"]
        real = Path(c["path"]).parent
        alias = real.parent / "-a-alias"  # sorts before the real folder
        alias.symlink_to(real, target_is_directory=True)
        self.ingest_all()
        claude_code.ingest_file(self.conn, alias / Path(c["path"]).name)
        copies = list(paths.archive_dir().rglob(f"{c['session_id']}.jsonl.gz"))
        self.assertEqual(
            copies, [paths.archive_dir() / c["project"] / f"{c['session_id']}.jsonl.gz"]
        )

    def test_killed_run_leftovers_are_removed(self):
        self.ingest_all()
        c = self.corpus["basic"]
        d = paths.archive_dir() / c["project"]
        old, fresh = (
            d / f"{c['session_id']}.jsonl.gz.{n}.tmp" for n in ("oldoldol", "newnewne")
        )
        for p in (old, fresh):
            p.write_bytes(b"partial")
        os.utime(old, (time.time() - 3600,) * 2)
        self.append("basic", generate.row("user", "one more", uuid="leftover-1"))
        self.ingest_all()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())  # may belong to a run in progress

    def test_archive_modes_are_owner_only(self):
        self.ingest_all()
        c = self.corpus["basic"]
        gz = paths.archive_dir() / c["project"] / f"{c['session_id']}.jsonl.gz"
        self.assertEqual(os.stat(gz).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(gz.parent).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(paths.archive_dir()).st_mode & 0o777, 0o700)


class IngestSkipsUnreadableTest(TempHome):
    def test_unreadable_and_vanished_files_are_skipped(self):
        corpus = generate.write_corpus(Path(self.claude_dir))
        proj = Path(corpus["basic"]["path"]).parent
        os.symlink(proj / "gone.jsonl", proj / "0000dead.jsonl")  # dangling
        locked = Path(corpus["resumed"]["path"])
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o600)
        conn = db.connect()
        self.addCleanup(conn.close)
        res = claude_code.ingest_all(conn)
        n = conn.execute("SELECT count(DISTINCT session_id) FROM events").fetchone()[0]
        self.assertGreaterEqual(n, 5)
        self.assertEqual(
            conn.execute(
                "SELECT count(*) FROM events WHERE session_id=?",
                (corpus["resumed"]["session_id"],),
            ).fetchone()[0],
            0,
        )
        self.assertGreater(res["events"], 0)


CHILD = """
import sys, time
from log_first_memory import db
from log_first_memory.ingest import claude_code
conn = db.connect()
for _ in range(80):
    claude_code.ingest_file(conn, sys.argv[1])
    time.sleep(0.002)
conn.close()
"""


class ConcurrentIngestTest(TempHome):
    def test_two_processes_on_a_growing_file_lose_nothing(self):
        proj = Path(self.claude_dir) / "projects" / "-Users-ana-projects-shop-api"
        proj.mkdir(parents=True)
        sid = "7777eeee-0000-4000-8000-00000000000a"
        path = proj / f"{sid}.jsonl"
        total = 150
        path.write_text("")
        db.connect().close()
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        env["LOG_FIRST_MEMORY_TRANSCRIPTS"] = str(Path(self.claude_dir) / "projects")
        (Path(self.home) / "config.json").write_text('{"archive_transcripts": false}')
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", CHILD, str(path)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(2)
        ]
        for i in range(total):
            r = generate.row(
                "user", f"message number {i}", uuid=f"u-{i:04d}", sessionId=sid
            )
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(r) + "\n")
            if i % 5 == 0:
                time.sleep(0.005)
        for p in procs:
            _, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err.decode())
        conn = db.connect()
        self.addCleanup(conn.close)
        claude_code.ingest_file(conn, path)
        rows = conn.execute(
            "SELECT seq, uuid FROM events WHERE session_id=? ORDER BY seq", (sid,)
        ).fetchall()
        self.assertEqual([r["seq"] for r in rows], list(range(1, total + 1)))
        self.assertEqual(
            sorted(r["uuid"] for r in rows), [f"u-{i:04d}" for i in range(total)]
        )


class IngestAllSurvivesDatabaseErrorTest(TempHome):
    def test_a_failing_file_is_counted_and_the_rest_ingested(self):
        corpus = generate.write_corpus(Path(self.claude_dir))
        conn = db.connect()
        self.addCleanup(conn.close)
        real = claude_code._ingest
        bad = str(corpus["resumed"]["path"])

        def flaky(c, path, cfg):
            if str(path) == bad:
                raise sqlite3.IntegrityError("simulated seq collision")
            return real(c, path, cfg)

        claude_code._ingest = flaky
        self.addCleanup(setattr, claude_code, "_ingest", real)
        res = claude_code.ingest_all(conn)
        self.assertEqual(res["failed"], 1)
        self.assertGreater(res["events"], 0)

    def test_seq_collision_rolls_back_the_file_and_keeps_its_offset(self):
        corpus = generate.write_corpus(Path(self.claude_dir))
        path = Path(corpus["resumed"]["path"])
        sid = corpus["resumed"]["session_id"]
        conn = db.connect()
        self.addCleanup(conn.close)
        with conn:  # a foreign writer takes seq 2 right after seq 1 is written
            conn.execute(
                "CREATE TRIGGER squat AFTER INSERT ON events WHEN NEW.seq = 1 BEGIN "
                "INSERT INTO events(session_id, seq, uuid, block) "
                "VALUES(NEW.session_id, 2, 'squatter', 0); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            claude_code.ingest_file(conn, path)
        self.assertIsNone(
            conn.execute(
                "SELECT 1 FROM ingest_state WHERE source_path=?", (str(path),)
            ).fetchone()
        )
        self.assertEqual(
            conn.execute(
                "SELECT count(*) FROM events WHERE session_id=?", (sid,)
            ).fetchone()[0],
            0,
        )


if __name__ == "__main__":
    unittest.main()
