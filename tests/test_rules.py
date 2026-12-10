import json
import os
from datetime import datetime, timezone
from pathlib import Path

from tests.helpers import TempHome
from fixtures import generate
from log_first_memory import cli, db, paths, rules
from log_first_memory.ingest import claude_code
from tests.test_cli import run_cli

NOW = datetime(2026, 1, 9, 0, 0, 0, tzinfo=timezone.utc)   # after correction_a, before correction_b
LATER = datetime(2026, 2, 1, 0, 0, 0, tzinfo=timezone.utc)


class RulesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.corpus = generate.write_corpus(Path(self.claude_dir))
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        claude_code.ingest_all(self.conn)

    def find(self, name, speaker, needle=None):
        sid = self.corpus[name]["session_id"]
        sql = "SELECT seq FROM events WHERE session_id=? AND speaker=?"
        args = [sid, speaker]
        if needle:
            sql += " AND text LIKE ?"
            args.append(f"%{needle}%")
        seq = self.conn.execute(sql + " ORDER BY seq", args).fetchall()[-1][0]
        return f"s:{sid[:8]}#{seq}"

    def status(self, rid):
        return self.conn.execute("SELECT status FROM cache WHERE id=?", (rid,)).fetchone()[0]

    def proposed_rule(self):
        rid, _ = rules.propose(self.conn, self.find("correction_a", "user", "tabs"),
                               text="Use spaces, never tabs.", standing=True, now=NOW)
        return rid

    def test_evidence_must_be_user(self):
        for speaker in ("agent", "tool"):
            sid = self.corpus["basic"]["session_id"]
            seq = self.conn.execute("SELECT seq FROM events WHERE session_id=? AND speaker=?",
                                    (sid, speaker)).fetchone()[0]
            with self.assertRaisesRegex(rules.RuleError, "evidence must be a user message"):
                rules.propose(self.conn, f"s:{sid[:8]}#{seq}", text="x", now=NOW)

    def non_human_refs(self):
        sid = self.corpus["non_human"]["session_id"]
        rows = self.conn.execute("SELECT seq, text FROM events WHERE session_id=? ORDER BY seq",
                                 (sid,)).fetchall()
        return sid, rows

    def test_only_human_words_are_evidence(self):
        sid, rows = self.non_human_refs()
        self.assertEqual(rows[0]["text"], "Always run the linter before committing.")
        self.assertEqual(len(rows), 12)
        rid, status = rules.propose(self.conn, f"s:{sid[:8]}#{rows[0]['seq']}",
                                    text="Run the linter.", standing=True, now=NOW)
        self.assertEqual(status, "proposed")
        for r in rows[1:]:
            with self.assertRaisesRegex(rules.RuleError, "evidence must be a user message",
                                        msg=r["text"]):
                rules.propose(self.conn, f"s:{sid[:8]}#{r['seq']}", text="x", now=NOW)
            with self.assertRaisesRegex(rules.RuleError, "evidence must be a user message",
                                        msg=r["text"]):
                rules.propose(self.conn, f"s:{sid[:8]}#{r['seq']}", matches=rid, now=NOW)

    def test_compact_and_sidechain_rows_stay_searchable_as_agent(self):
        sid, rows = self.non_human_refs()
        by_text = {r["text"]: r["seq"] for r in rows}
        for text in ("Summary of the earlier conversation.", "Subagent instruction text."):
            e = self.conn.execute("SELECT speaker FROM events WHERE session_id=? AND seq=?",
                                  (sid, by_text[text])).fetchone()
            self.assertEqual(e["speaker"], "agent")
        for text in generate.NON_HUMAN_TEXTS:
            e = self.conn.execute("SELECT speaker FROM events WHERE session_id=? AND seq=?",
                                  (sid, by_text[text])).fetchone()
            self.assertEqual(e["speaker"], "tool", text)

    def test_two_sessions_to_proposed(self):
        a = self.find("correction_a", "user", "tabs")
        b = self.find("correction_b", "user", "tabs")
        rid, st = rules.propose(self.conn, a, text="Use spaces, never tabs.", now=NOW)
        self.assertEqual(st, "candidate")
        self.assertEqual(rules.propose(self.conn, a, matches=rid, now=NOW)[1], "candidate")
        self.assertEqual(rules.propose(self.conn, b, matches=rid, now=NOW), (rid, "proposed"))
        self.assertEqual(rules.pending_count(self.conn), 1)

    def test_standing_instruction_proposes_at_once(self):
        rid, st = rules.propose(self.conn, self.find("correction_a", "user", "tabs"),
                                text="Use spaces.", standing=True, now=NOW)
        self.assertEqual(st, "proposed")

    def test_rejected_stays_rejected(self):
        rid, _ = rules.propose(self.conn, self.find("correction_a", "user", "tabs"),
                               text="Use spaces.", now=NOW)
        rules.reject(self.conn, rid)
        before = rules.pending_count(self.conn)
        for name in ("correction_a", "correction_b"):
            rules.propose(self.conn, self.find(name, "user", "tabs"), matches=rid, now=NOW)
        self.assertEqual(self.status(rid), "rejected")
        self.assertEqual(rules.pending_count(self.conn), before)
        refs = json.loads(self.conn.execute("SELECT source_refs FROM cache WHERE id=?",
                                            (rid,)).fetchone()[0])
        self.assertEqual(len(refs), 2)

    def test_recurrence_flags_active_rule(self):
        rid = self.proposed_rule()
        rules.approve(self.conn, rid, now=NOW)
        # correction_a is older than approval: stays active
        rules.propose(self.conn, self.find("correction_a", "user", "tabs"), matches=rid, now=NOW)
        self.assertEqual(self.status(rid), "active")
        rules.propose(self.conn, self.find("correction_b", "user", "tabs"), matches=rid, now=NOW)
        self.assertEqual(self.status(rid), "needs-rewording")
        self.assertEqual(rules.pending_count(self.conn), 1)

    def test_approve_refused_for_dreamer(self):
        rid = self.proposed_rule()
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        with self.assertRaises(rules.RuleError):
            rules.approve(self.conn, rid, now=NOW)
        self.assertEqual(self.status(rid), "proposed")

    def test_dreamer_cannot_mutate_rules(self):
        proposed = self.proposed_rule()
        active = self.proposed_rule()
        rules.approve(self.conn, active, now=NOW)
        calls = {
            "approve": (lambda: rules.approve(self.conn, proposed, now=NOW), proposed),
            "edit": (lambda: rules.edit(self.conn, active, "Changed."), active),
            "reject": (lambda: rules.reject(self.conn, proposed), proposed),
            "retire": (lambda: rules.retire(self.conn, active), active),
        }
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        for name, (call, rid) in calls.items():
            with self.subTest(name):
                before = tuple(self.conn.execute("SELECT * FROM cache WHERE id=?",
                                                 (rid,)).fetchone())
                with self.assertRaises(rules.RuleError):
                    call()
                after = tuple(self.conn.execute("SELECT * FROM cache WHERE id=?",
                                                (rid,)).fetchone())
                self.assertEqual(before, after)

    def test_approve_state_checks(self):
        rid, _ = rules.propose(self.conn, self.find("correction_a", "user", "tabs"),
                               text="Use spaces.", now=NOW)
        with self.assertRaises(rules.RuleError):
            rules.approve(self.conn, rid, now=NOW)

    def test_rule_cap(self):
        paths.config_path().write_text(json.dumps({"budget_rules": 2}))
        ids = []
        for i in range(3):
            rid, _ = rules.propose(self.conn, self.find("correction_a", "user", "tabs"),
                                   text=f"rule {i}", standing=True, now=NOW)
            ids.append(rid)
        rules.approve(self.conn, ids[0], now=NOW)
        rules.approve(self.conn, ids[1], now=LATER)
        with self.assertRaises(rules.RuleError) as cm:
            rules.approve(self.conn, ids[2], now=LATER)
        self.assertIn(str(ids[0]), str(cm.exception))
        self.assertIn(str(ids[1]), str(cm.exception))
        self.assertEqual(self.status(ids[2]), "proposed")

    def test_edit_keeps_status(self):
        rid = self.proposed_rule()
        rules.edit(self.conn, rid, "Indent with spaces.")
        self.assertEqual(self.status(rid), "proposed")
        rules.approve(self.conn, rid, now=NOW)
        rules.propose(self.conn, self.find("correction_b", "user", "tabs"), matches=rid, now=NOW)
        rules.edit(self.conn, rid, "Indent with four spaces.")
        self.assertEqual(self.status(rid), "needs-rewording")
        rules.approve(self.conn, rid, now=LATER)
        self.assertEqual(self.status(rid), "active")

    def test_approved_rule_is_rendered(self):
        rid = self.proposed_rule()
        rules.approve(self.conn, rid, now=NOW)
        hot = paths.hot_path().read_text()
        self.assertIn("## Rules", hot)
        self.assertIn("Use spaces, never tabs.", hot)
        rules.retire(self.conn, rid)
        self.assertNotIn("Use spaces, never tabs.", paths.hot_path().read_text())

    def test_reject_and_retire_transitions(self):
        rid = self.proposed_rule()
        with self.assertRaises(rules.RuleError):
            rules.retire(self.conn, rid)
        rules.reject(self.conn, rid)
        with self.assertRaises(rules.RuleError):
            rules.approve(self.conn, rid, now=NOW)

    def test_retire_suggest_and_listing(self):
        rid = self.proposed_rule()
        rules.approve(self.conn, rid, now=datetime(2025, 6, 1, tzinfo=timezone.utc))
        rules.retire_suggest(self.conn, rid)   # 90+ active days since 2025-06-01? no: few sessions
        self.assertEqual(self.conn.execute("SELECT count(*) FROM meta WHERE key=?",
                                           (f"retire_suggest:{rid}",)).fetchone()[0], 0)
        with self.conn:
            for d in range(100):
                self.conn.execute("INSERT INTO sessions(id, started_at, is_dreamer) VALUES(?,?,0)",
                                  (f"x{d:07d}", f"2025-{7 + d // 28:02d}-{1 + d % 28:02d}T00:00:00Z"))
        rules.retire_suggest(self.conn, rid)
        out = rules.format_listing(self.conn)
        self.assertIn("Suggested for retirement", out)
        self.assertIn(self.find("correction_a", "user", "tabs"), out)

    def test_cli_lifecycle(self):
        a = self.find("correction_a", "user", "tabs")
        os.environ["LOG_FIRST_MEMORY_DREAMER"] = "1"
        code, out, _ = run_cli("dream-write", "propose-rule", a, "--text", "Use spaces.",
                               "--standing")
        self.assertEqual(code, 0)
        del os.environ["LOG_FIRST_MEMORY_DREAMER"]
        code, out, _ = run_cli("rules")
        self.assertIn("Waiting for your decision", out)
        self.assertIn("proposed", out)
        self.assertEqual(run_cli("rules", "list")[1], out)
        rid = self.conn.execute("SELECT id FROM cache WHERE kind='rule'").fetchone()[0]
        self.assertEqual(run_cli("rules", "approve", str(rid))[0], 0)
        self.assertIn("Active", run_cli("rules", "list")[1])
        self.assertEqual(run_cli("rules", "retire", str(rid))[0], 0)
        self.assertNotIn("retired", run_cli("rules", "list")[1])
        self.assertIn("retired", run_cli("rules", "list", "--all")[1])
        self.assertEqual(run_cli("rules", "approve", "999")[0], 2)
