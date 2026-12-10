"""Weekly figures that show whether the system is improving."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

_LOOKUP_TOOLS = ("search", "sql", "read")
_EVENT_COLUMNS = {"promoted": "promoted", "evicted": "evicted", "replaced": "replaced",
                  "rule_proposed": "rules_proposed", "rule_approved": "rules_approved",
                  "rule_rejected": "rules_rejected", "rule_flagged": "rules_flagged"}
_COLUMNS = [  # (key, header, width)
    ("week", "week", 8), ("sessions", "sess", 5), ("events", "events", 7),
    ("lookups", "look", 5), ("read_share", "read%", 6), ("lookups_per_answer", "l/ans", 6),
    ("cache_active", "cache", 5), ("promoted", "prom", 5), ("evicted", "evic", 5),
    ("replaced", "repl", 5), ("rules_proposed", "r.prp", 5), ("rules_approved", "r.apr", 5),
    ("rules_rejected", "r.rej", 5), ("rules_flagged", "r.flg", 5),
]
_LEGEND = ("sess, events: non-dreamer sessions and events; look: search+sql+read calls",
           "read%: reads / look; l/ans: mean lookups before each read",
           "cache: active facts + live rules (current week only; - for past weeks)",
           "prom, evic, repl: facts promoted, evicted, replaced",
           "r.prp, r.apr, r.rej, r.flg: rules proposed, approved, rejected, flagged")


def _week_label(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def _label_of(ts: str):
    try:
        return _week_label(date.fromisoformat((ts or "")[:10]))
    except ValueError:
        return None


def _count_by_week(conn, sql: str, args: tuple, labels: set) -> dict:
    counts: dict = defaultdict(int)
    for day, n in conn.execute(sql, args):
        label = _label_of(day)
        if label in labels:
            counts[label] += n
    return counts


def _lookups_per_answer(conn, since: str, labels: set) -> dict:
    """Per week, the mean count of search/sql rows before each read, per caller session."""
    rows = conn.execute(
        "SELECT session_id_caller, tool, substr(ts, 1, 10) FROM access_log "
        "WHERE tool IN ('search','sql','read') AND COALESCE(session_id_caller, '') <> '' "
        "AND ts >= ? ORDER BY session_id_caller, ts, id", (since,))
    pending: dict = defaultdict(int)
    per_week: dict = defaultdict(list)
    for caller, tool, day in rows:
        if tool == "read":
            label = _label_of(day)
            if label in labels:
                per_week[label].append(pending[caller])
            pending[caller] = 0
        else:
            pending[caller] += 1
    return {k: sum(v) / len(v) for k, v in per_week.items()}


def weekly(conn, weeks: int = 8, now: datetime | None = None) -> list[dict]:
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    starts = [monday - timedelta(weeks=i) for i in range(max(weeks, 1) - 1, -1, -1)]
    labels = [_week_label(d) for d in starts]
    wanted = set(labels)
    since = starts[0].isoformat()

    sessions = _count_by_week(
        conn, "SELECT substr(started_at, 1, 10), count(*) FROM sessions "
              "WHERE COALESCE(is_dreamer, 0)=0 AND started_at >= ? GROUP BY 1", (since,), wanted)
    events = _count_by_week(
        conn, "SELECT substr(e.ts, 1, 10), count(*) FROM events e JOIN sessions s "
              "ON s.id=e.session_id WHERE COALESCE(s.is_dreamer, 0)=0 AND e.ts >= ? GROUP BY 1",
        (since,), wanted)
    reads = _count_by_week(
        conn, "SELECT substr(ts, 1, 10), count(*) FROM access_log WHERE tool='read' "
              "AND ts >= ? GROUP BY 1", (since,), wanted)
    lookups = _count_by_week(
        conn, "SELECT substr(ts, 1, 10), count(*) FROM access_log WHERE tool IN "
              "('search','sql','read') AND ts >= ? GROUP BY 1", (since,), wanted)
    per_answer = _lookups_per_answer(conn, since, wanted)
    # A database not yet opened read-write by this version has no cache_events table.
    has_events = conn.execute("SELECT 1 FROM sqlite_master WHERE name='cache_events'").fetchone()
    by_event = {ev: _count_by_week(
        conn, "SELECT substr(ts, 1, 10), count(*) FROM cache_events WHERE event=? "
              "AND ts >= ? GROUP BY 1", (ev, since), wanted) if has_events else {}
        for ev in _EVENT_COLUMNS}
    active = conn.execute(
        "SELECT count(*) FROM cache WHERE (kind='fact' AND status='active') "
        "OR (kind='rule' AND status IN ('active','needs-rewording'))").fetchone()[0]

    rows = []
    for label in labels:
        row = {"week": label, "sessions": sessions[label], "events": events[label],
               "lookups": lookups[label],
               "read_share": reads[label] / lookups[label] if lookups[label] else 0.0,
               "lookups_per_answer": per_answer.get(label),
               "cache_active": active if label == labels[-1] else None}
        for ev, col in _EVENT_COLUMNS.items():
            row[col] = by_event[ev].get(label, 0)
        rows.append(row)
    return rows


def _cell(key: str, value) -> str:
    if value is None:
        return "-"
    if key == "read_share":
        return f"{value * 100:.0f}%"
    if isinstance(value, float):
        return f"{value:.1f}"
    return str(value)


def format_table(rows: list[dict]) -> str:
    def line(cells):
        return " ".join(c.rjust(w) if i else c.ljust(w)
                        for i, (c, (_, _, w)) in enumerate(zip(cells, _COLUMNS)))
    out = [line([h for _, h, _ in _COLUMNS])]
    out += [line([_cell(k, r[k]) for k, _, _ in _COLUMNS]) for r in rows]
    return "\n".join(out + [""] + list(_LEGEND))
