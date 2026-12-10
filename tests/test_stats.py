import json
import os
from datetime import datetime, timezone
from pathlib import Path

from tests.helpers import TempHome
from tests.test_cli import run_cli
from fixtures import generate
from log_first_memory import cache, db, rules, stats
from log_first_memory.ingest import claude_code

# 2026-01-07 is a Wednesday in ISO week 2026-W02.
NOW = datetime(2026, 1, 7, 12, 0, 0, tzinfo=timezone.utc)
KEYS = ["week", "sessions", "events", "lookups", "read_share", "lookups_per_answer",
        "cache_active", "promoted", "evicted", "replaced", "rules_proposed",
        "rules_approved", "rules_rejected", "rules_flagged"]


class StatsBase(TempHome):
    def setUp(self):
        super().setUp()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)

    def add_session(self, sid, started, events=(), dreamer=0):
        with self.conn:
            self.conn.execute("INSERT INTO sessions(id, started_at, is_dreamer) VALUES(?,?,?)",
                              (sid, started, dreamer))
            for seq, ts in enumerate(events, 1):
                self.conn.execute("INSERT INTO events(session_id, seq, ts, uuid, block) "
                                  "VALUES(?,?,?,?,0)", (sid, seq, ts, f"{sid}-{seq}"))

    def add_access(self, tools, caller="c1", day="2026-01-07"):
        with self.conn:
            for i, tool in enumerate(tools):
                self.conn.execute(
                    "INSERT INTO access_log(ts, session_id_caller, tool, query) VALUES(?,?,?,?)",
                    (f"{day}T10:00:{i:02d}Z", caller, tool, "q"))

    def week(self, label, weeks=8):
        return {r["week"]: r for r in stats.weekly(self.conn, weeks, NOW)}[label]


class WeeklyTest(StatsBase):
    def test_week_buckets(self):
        # Sunday 2026-01-04 closes W01; Monday 2026-01-05 opens W02.
        self.add_session("s1", "2026-01-04T23:59:59Z",
                         ["2026-01-04T23:59:59Z", "2026-01-05T00:00:00Z"])
        self.add_session("s2", "2026-01-05T00:00:00Z", ["2026-01-05T00:00:01Z"])
        self.add_session("dr", "2026-01-06T00:00:00Z", ["2026-01-06T00:00:00Z"], dreamer=1)
        rows = stats.weekly(self.conn, 3, NOW)
        self.assertEqual([r["week"] for r in rows], ["2025-W52", "2026-W01", "2026-W02"])
        self.assertEqual(set(rows[0]), set(KEYS))
        self.assertEqual((rows[0]["sessions"], rows[0]["events"]), (0, 0))
        self.assertEqual((rows[1]["sessions"], rows[1]["events"]), (1, 1))
        self.assertEqual((rows[2]["sessions"], rows[2]["events"]), (1, 2))

    def test_read_share(self):
        self.add_access(["search", "sql", "search", "read"])
        row = self.week("2026-W02")
        self.assertEqual(row["lookups"], 4)
        self.assertEqual(row["read_share"], 0.25)

    def test_lookups_per_answer(self):
        self.add_access(["search", "search", "read", "sql", "read"])
        self.assertEqual(self.week("2026-W02")["lookups_per_answer"], 1.5)

    def test_lookups_per_answer_is_per_caller_and_skips_empty_caller(self):
        self.add_access(["search", "read"], caller="a")
        self.add_access(["sql", "sql", "sql", "read"], caller="b")
        self.add_access(["search", "search", "search", "search", "read"], caller="")
        row = self.week("2026-W02")
        self.assertEqual(row["lookups_per_answer"], 2.0)
        self.assertEqual(row["lookups"], 11)

    def test_no_reads_gives_none(self):
        self.add_access(["search"])
        row = self.week("2026-W02")
        self.assertIsNone(row["lookups_per_answer"])
        self.assertEqual(row["read_share"], 0.0)

    def test_empty_db(self):
        rows = stats.weekly(self.conn, 4, NOW)
        self.assertEqual(len(rows), 4)
        for r in rows:
            self.assertEqual(r["sessions"] + r["events"] + r["lookups"], 0)
            self.assertEqual(r["read_share"], 0.0)
            self.assertIsNone(r["lookups_per_answer"])
        text = stats.format_table(rows)
        self.assertIn("2026-W02", text)
        self.assertIn("-", text)
        self.assertTrue(all(len(line) <= 100 for line in text.splitlines()))

    def test_old_database_without_cache_events(self):
        with self.conn:
            self.conn.execute("DROP TABLE cache_events")
        self.assertEqual(self.week("2026-W02")["promoted"], 0)

    def test_format_table_percent(self):
        self.add_access(["search", "sql", "search", "read"])
        text = stats.format_table(stats.weekly(self.conn, 2, NOW))
        self.assertIn("25%", text)


class CacheEventsTest(StatsBase):
    def setUp(self):
        super().setUp()
        self.corpus = generate.write_corpus(Path(self.claude_dir))
        claude_code.ingest_all(self.conn)
        sid = self.corpus["basic"]["session_id"]
        self.ref = f"s:{sid[:8]}#1"

    def events(self):
        return [tuple(r) for r in self.conn.execute(
            "SELECT cache_id, event FROM cache_events ORDER BY rowid")]

    def write_config(self, **values):
        os.makedirs(self.home, exist_ok=True)
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump(values, f)

    def test_fact_promoted(self):
        fid = cache.add_fact(self.conn, "a fact", [self.ref], "global", now=NOW)
        self.assertEqual(self.events(), [(fid, "promoted")])

    def test_budget_eviction(self):
        self.write_config(budget_lines=1)
        a = cache.add_fact(self.conn, "one", [self.ref], "global", now=NOW)
        b = cache.add_fact(self.conn, "two", [self.ref], "global", now=NOW)
        self.assertEqual(self.events(), [(a, "promoted"), (a, "evicted"), (b, "promoted")])

    def test_stale_eviction(self):
        self.write_config(evict_active_days=1)
        fid = cache.add_fact(self.conn, "one", [self.ref], "global", now=NOW)
        with self.conn:
            self.conn.execute("UPDATE cache SET last_hit_at='2000-01-01T00:00:00Z'")
        self.assertEqual(cache.evict_stale(self.conn, NOW), [fid])
        self.assertEqual(self.events(), [(fid, "promoted"), (fid, "evicted")])

    def test_budget_eviction_and_replacement(self):
        sid = self.corpus["basic"]["session_id"]
        seqs = [r[0] for r in self.conn.execute(
            "SELECT seq FROM events WHERE session_id=? ORDER BY seq", (sid,))]
        a = cache.add_fact(self.conn, "old", [f"s:{sid[:8]}#{seqs[0]}"], "global", now=NOW)
        cache.supersede(self.conn, f"s:{sid[:8]}#{seqs[0]}", f"s:{sid[:8]}#{seqs[-1]}",
                        "newer", now=NOW)
        self.assertEqual(self.events(), [(a, "promoted"), (a, "replaced")])

    def test_rule_lifecycle_events(self):
        sid = self.corpus["correction_a"]["session_id"]
        seq = self.conn.execute("SELECT seq FROM events WHERE session_id=? AND speaker='user' "
                                "ORDER BY seq", (sid,)).fetchall()[-1][0]
        ref = f"s:{sid[:8]}#{seq}"
        rid, _ = rules.propose(self.conn, ref, text="Use spaces.", standing=True, now=NOW)
        rules.approve(self.conn, rid, now=NOW)
        rules.retire(self.conn, rid)
        rid2, _ = rules.propose(self.conn, ref, text="Other.", standing=True, now=NOW)
        rules.reject(self.conn, rid2)
        rid3, st = rules.propose(self.conn, ref, text="Cand.", now=NOW)
        self.assertEqual(st, "candidate")
        self.assertEqual(self.events(), [
            (rid, "rule_proposed"), (rid, "rule_approved"), (rid, "rule_retired"),
            (rid2, "rule_proposed"), (rid2, "rule_rejected")])

    def test_candidate_to_proposed_and_flagged(self):
        sa = self.corpus["correction_a"]["session_id"]
        sb = self.corpus["correction_b"]["session_id"]

        def last_user(sid):
            seq = self.conn.execute("SELECT seq FROM events WHERE session_id=? AND "
                                    "speaker='user' ORDER BY seq", (sid,)).fetchall()[-1][0]
            return f"s:{sid[:8]}#{seq}"
        rid, st = rules.propose(self.conn, last_user(sa), text="Use spaces.", now=NOW)
        self.assertEqual(st, "candidate")
        self.assertEqual(self.events(), [])
        _, st = rules.propose(self.conn, last_user(sb), matches=rid, now=NOW)
        self.assertEqual(st, "proposed")
        rules.approve(self.conn, rid, now=NOW)
        later = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.conn.execute("UPDATE cache SET approved_at='2000-01-01T00:00:00Z'")
        self.conn.commit()
        _, st = rules.propose(self.conn, last_user(sb), matches=rid, now=later)
        self.assertEqual(st, "needs-rewording")
        self.assertEqual([e for _, e in self.events()],
                         ["rule_proposed", "rule_approved", "rule_flagged"])

    def test_weekly_counts_from_events(self):
        with self.conn:
            for cid, ev in [(1, "promoted"), (2, "promoted"), (1, "evicted"),
                            (3, "replaced"), (4, "rule_proposed"), (4, "rule_approved"),
                            (5, "rule_rejected"), (4, "rule_flagged")]:
                self.conn.execute("INSERT INTO cache_events VALUES(?,?,?)",
                                  (cid, "2026-01-06T09:00:00Z", ev))
            self.conn.execute("INSERT INTO cache_events VALUES(1,'2025-12-30T09:00:00Z',"
                              "'promoted')")
        row = self.week("2026-W02")
        self.assertEqual([row[k] for k in ("promoted", "evicted", "replaced", "rules_proposed",
                                           "rules_approved", "rules_rejected",
                                           "rules_flagged")], [2, 1, 1, 1, 1, 1, 1])
        self.assertEqual(self.week("2026-W01")["promoted"], 1)

    def test_cache_active_current_week_only(self):
        with self.conn:
            for kind, status in [("fact", "active"), ("fact", "evicted"), ("rule", "active"),
                                 ("rule", "needs-rewording"), ("rule", "proposed")]:
                self.conn.execute("INSERT INTO cache(kind, status) VALUES(?,?)", (kind, status))
        rows = stats.weekly(self.conn, 3, NOW)
        self.assertEqual([r["cache_active"] for r in rows], [None, None, 3])


class CliTest(TempHome):
    def test_stats_command_read_only_and_weeks(self):
        db.connect().close()
        code, out, err = run_cli("stats", "--weeks", "3")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(out.strip().splitlines()) >= 4, True)
        self.assertEqual(os.stat(self.home + "/memory.db").st_mode & 0o777, 0o600)

    def test_stats_without_db(self):
        code, _, err = run_cli("stats")
        self.assertEqual(code, 2)
        self.assertIn("not initialised", err)
