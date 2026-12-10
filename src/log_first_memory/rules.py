"""Behaviour rules: proposed from user messages only, approved only by a human."""
import json
import os
import sqlite3
from datetime import datetime

from . import cache, config, db, refs


class RuleError(ValueError):
    pass


_PENDING = ("proposed", "needs-rewording")
_COUNTED = ("active", "needs-rewording")


def _rule(conn, rule_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cache WHERE id=? AND kind='rule'", (rule_id,)).fetchone()
    if row is None:
        raise RuleError(f"no rule with id {rule_id}")
    return row


def _refuse_dreamer() -> None:
    if os.environ.get("LOG_FIRST_MEMORY_DREAMER") == "1":
        raise RuleError("the dreamer cannot change rules")


def _set_status(conn, rule_id: int, status: str, event: str, now_s: str, **extra) -> None:
    cols = "".join(f", {k}=?" for k in extra)
    with conn:
        conn.execute(f"UPDATE cache SET status=?{cols} WHERE id=?",
                     (status, *extra.values(), rule_id))
        cache._record(conn, rule_id, event, now_s)
    cache.write_hot(conn)


def _require(row, allowed: tuple, action: str) -> None:
    if row["status"] not in allowed:
        raise RuleError(f"cannot {action} rule {row['id']}: it is {row['status']}")


def propose(conn, ref: str, text: str | None = None, matches: int | None = None,
            standing: bool = False, scope: str = "global",
            now: datetime | None = None) -> tuple[int, str]:
    if (text is None) == (matches is None):
        raise RuleError("give either text (new rule) or matches (existing rule id)")
    sid, seq, ts = cache._resolve_ref(conn, ref)
    typed = conn.execute(
        "SELECT 1 FROM events WHERE session_id=? AND seq=? AND speaker='user' "
        "AND kind='user_text' AND sidechain=0 AND bulk=0", (sid, seq)).fetchone()
    if typed is None:
        raise RuleError("evidence must be a user message")
    canonical = refs.format_ref(sid, seq)
    now_s = cache._iso(cache._now(now))
    if matches is None:
        line = " ".join(text.split())[:config.load()["line_max_chars"]]
        if not line:
            raise RuleError("rule text is empty")
        status = "proposed" if standing else "candidate"
        with conn:
            cur = conn.execute(
                "INSERT INTO cache(kind, scope, text, source_refs, hits, last_hit_at, status, "
                "created_at) VALUES('rule', ?, ?, ?, 0, ?, ?, ?)",
                (scope, line, json.dumps([canonical]), now_s, status, now_s))
            if status == "proposed":
                cache._record(conn, cur.lastrowid, "rule_proposed", now_s)
        return cur.lastrowid, status
    row = _rule(conn, matches)
    evidence = cache._source_refs(row["source_refs"])
    if canonical not in evidence:
        evidence.append(canonical)
    status = row["status"]
    if status == "candidate":
        sessions = {cache._resolve_ref(conn, r)[0] for r in evidence}
        if len(sessions) >= 2:
            status = "proposed"
    elif status == "active" and (ts or "")[:19] > (row["approved_at"] or "")[:19]:
        status = "needs-rewording"
    with conn:
        conn.execute("UPDATE cache SET source_refs=?, status=? WHERE id=?",
                     (json.dumps(evidence), status, matches))
        if status != row["status"]:
            cache._record(conn, matches, "rule_proposed" if status == "proposed"
                          else "rule_flagged", now_s)
    if status != row["status"]:
        cache.write_hot(conn)
    return matches, status


def approve(conn, rule_id: int, now: datetime | None = None) -> None:
    _refuse_dreamer()
    row = _rule(conn, rule_id)
    _require(row, _PENDING, "approve")
    budget = config.load()["budget_rules"]
    counted = conn.execute(
        f"SELECT id FROM cache WHERE kind='rule' AND status IN ('active','needs-rewording') "
        "ORDER BY last_hit_at, id").fetchall()
    if row["status"] not in _COUNTED and len(counted) >= budget:
        oldest = ", ".join(str(r["id"]) for r in counted[:3])
        raise RuleError(f"rule budget of {budget} is full; retire one first "
                        f"(least recently used: {oldest})")
    now_s = cache._iso(cache._now(now))
    _set_status(conn, rule_id, "active", "rule_approved", now_s,
                approved_at=now_s, last_hit_at=now_s)


def reject(conn, rule_id: int) -> None:
    _refuse_dreamer()
    _require(_rule(conn, rule_id), ("candidate", "proposed"), "reject")
    _set_status(conn, rule_id, "rejected", "rule_rejected", cache._iso(cache._now(None)))


def retire(conn, rule_id: int) -> None:
    _refuse_dreamer()
    _require(_rule(conn, rule_id), _COUNTED, "retire")
    with conn:
        conn.execute("DELETE FROM meta WHERE key=?", (f"retire_suggest:{rule_id}",))
    _set_status(conn, rule_id, "retired", "rule_retired", cache._iso(cache._now(None)))


def edit(conn, rule_id: int, text: str) -> None:
    _refuse_dreamer()
    _rule(conn, rule_id)
    line = " ".join(text.split())[:config.load()["line_max_chars"]]
    if not line:
        raise RuleError("rule text is empty")
    with conn:
        conn.execute("UPDATE cache SET text=? WHERE id=?", (line, rule_id))
    cache.write_hot(conn)


def retire_suggest(conn, rule_id: int, now: datetime | None = None) -> bool:
    """Mark an unused active rule for the owner's attention. True when marked."""
    row = _rule(conn, rule_id)
    _require(row, ("active",), "suggest retiring")
    if cache.active_days_since(conn, row["last_hit_at"] or "") < \
            config.load()["retire_rule_active_days"]:
        return False
    db.set_meta(conn, f"retire_suggest:{rule_id}", cache._iso(cache._now(now)))
    return True


def listing(conn, statuses: list[str] | None = None) -> list[sqlite3.Row]:
    sql = ("SELECT c.*, EXISTS(SELECT 1 FROM meta WHERE key='retire_suggest:' || c.id) "
           "AS suggested FROM cache c WHERE kind='rule'")
    args: list = []
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args = list(statuses)
    return conn.execute(sql + " ORDER BY c.id", args).fetchall()


def pending_count(conn) -> int:
    return conn.execute("SELECT count(*) FROM cache WHERE kind='rule' AND status IN "
                        "('proposed','needs-rewording')").fetchone()[0]


def _row_text(r) -> str:
    evidence = " ".join(cache._source_refs(r["source_refs"]))
    return f"  #{r['id']} [{r['status']}] {r['text']}  evidence: {evidence}"


def format_listing(conn, show_all: bool = False) -> str:
    rows = listing(conn)
    groups = [
        ("Waiting for your decision", [r for r in rows if r["status"] in _PENDING]),
        ("Active", [r for r in rows if r["status"] in _COUNTED and not r["suggested"]
                    and r["status"] == "active"]),
        ("Suggested for retirement", [r for r in rows if r["status"] == "active"
                                      and r["suggested"]]),
    ]
    if show_all:
        shown = {"proposed", "needs-rewording", "active"}
        groups.append(("Other", [r for r in rows if r["status"] not in shown]))
    out = []
    for title, members in groups:
        if members:
            out += [f"{title}:"] + [_row_text(r) for r in members]
    return "\n".join(out) if out else "No rules."
