"""The read-only tools: describe, read and sql."""
import os
import re
import sqlite3
import time

from . import access, cache, config, db, refs

ERROR_PREFIX = "error: "
READ_EVENT_CHARS = 4000
_SQL_NOTICE_RESERVE = 80
_SQL_EXTRA_ROWS = 1000  # rows counted past the cap before giving up
_PROGRESS_STEPS = 1000


class SqlTimeout(Exception):
    pass
_ALLOWED_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}


def parse_range(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+)-(\d+)", text.strip())
    if not m or int(m.group(1)) > int(m.group(2)):
        raise ValueError(f"bad range {text!r}, expected <from>-<to> with from <= to")
    return int(m.group(1)), int(m.group(2))


def _cut(value, limit: int) -> str:
    s = " ".join(str(value).split())
    return s if len(s) <= limit else s[:limit] + "…"


def describe() -> str:
    conn = db.connect(readonly=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name")]
        virtual = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND sql LIKE 'CREATE VIRTUAL%'")]
        tables = [t for t in tables
                  if not any(t.startswith(v + "_") for v in virtual)]
        lines = []
        for t in tables:
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')]
            count = conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            lines.append(f"{t} ({count} rows)")
            lines.append("  columns: " + ", ".join(cols))
            sample = conn.execute(f'SELECT * FROM "{t}" LIMIT 1').fetchone()
            if sample is not None:
                lines.append("  sample: " + "; ".join(
                    f"{c}={_cut(v, 80)}" for c, v in zip(cols, tuple(sample))))
        first, last = conn.execute(
            "SELECT MIN(started_at), MAX(ended_at) FROM sessions").fetchone()
        lines.append(f"date range: {first or 'n/a'} .. {last or 'n/a'}")
        lines.append("pointer format: s:<first 8 chars of session id>#<seq>")
        return "\n".join(lines)
    finally:
        conn.close()


def read_window(session: str, seq_from: int, seq_to: int) -> str:
    cap = config.load()["read_max_events"]
    conn = db.connect(readonly=True)
    try:
        sid = refs.resolve_session(conn, session)
        rows = conn.execute(
            "SELECT seq, ts, speaker, kind, tool, text FROM events "
            "WHERE session_id=? AND seq BETWEEN ? AND ? ORDER BY seq LIMIT ?",
            (sid, seq_from, seq_to, cap + 1)).fetchall()
    finally:
        conn.close()
    if not rows:
        access.log("read", f"{refs.format_ref(sid, seq_from)}-{seq_to}", sid)
        return "no events in range"
    more = len(rows) > cap
    rows = rows[:cap]
    out = []
    for r in rows:
        tool = f" {r['tool']}" if r["tool"] else ""
        text = r["text"] or ""
        extra = len(text) - READ_EVENT_CHARS
        if extra > 0:
            text = (text[:READ_EVENT_CHARS] + f"\n[truncated, {extra} more characters; "
                    "use recall sql to fetch the rest]")
        out.append(f"#{r['seq']} {r['ts']} {r['speaker']}/{r['kind']}{tool}\n{text}")
    if more:
        out.append(f"… truncated at {cap} events; continue from {rows[-1]['seq'] + 1}")
    first, last = rows[0]["seq"], rows[-1]["seq"]
    access.log("read", f"{refs.format_ref(sid, seq_from)}-{seq_to}", sid, first, last, 1)
    _record_hits(sid, first, last)
    return "\n".join(out)


def _record_hits(session_id: str, seq_from: int, seq_to: int) -> None:
    if os.environ.get("LOG_FIRST_MEMORY_DREAMER") == "1":
        return
    try:
        conn = db.connect()
        try:
            cache.record_read_hits(conn, session_id, seq_from, seq_to)
        finally:
            conn.close()
    except Exception:  # a lookup must not fail because hit counting failed
        pass


def _single_statement(text: str) -> str:
    s = text.strip()
    if not s.endswith(";"):
        s += ";"
    for i, ch in enumerate(s):
        if ch == ";" and sqlite3.complete_statement(s[:i + 1]):
            if s[i + 1:].strip():
                raise ValueError("only one statement is allowed")
            return s[:i + 1]
    raise ValueError("incomplete statement")


def _authorizer(action, arg1, arg2, dbname, source):
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    # FTS5 reads the read-only data_version pragma while answering a MATCH.
    if action == sqlite3.SQLITE_PRAGMA and arg1 == "data_version" and arg2 is None:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _cell(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bytes):
        v = repr(v)
    return str(v).replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _run(statement: str) -> str:
    cfg = config.load()
    max_rows, max_chars = cfg["sql_max_rows"], cfg["sql_max_chars"]
    stmt = _single_statement(statement)
    conn = db.connect(readonly=True)
    try:
        conn.set_authorizer(_authorizer)
        deadline = time.monotonic() + cfg["sql_timeout_seconds"]
        timed_out = []

        def _expired():
            if time.monotonic() > deadline:
                timed_out.append(True)
                return 1  # abort the statement
            return 0

        conn.set_progress_handler(_expired, _PROGRESS_STEPS)
        try:
            return _fetch(conn, stmt, max_rows, max_chars)
        except sqlite3.OperationalError:
            if timed_out:
                raise SqlTimeout(f"query exceeded the time limit of "
                                 f"{cfg['sql_timeout_seconds']} seconds") from None
            raise
    finally:
        conn.close()


def _fetch(conn, stmt: str, max_rows: int, max_chars: int) -> str:
    cur = conn.execute(stmt)
    header = "\t".join(d[0] for d in cur.description or [])
    out, size, emitted = [header], len(header), 0
    budget = max_chars - _SQL_NOTICE_RESERVE
    pending, cut, more = 0, False, False  # rows read but not shown; whether output was cut
    for row in cur:
        line = "\t".join(_cell(v) for v in row)
        if emitted >= max_rows or size + 1 + len(line) > budget:
            cut = True
            if emitted == 0 and emitted < max_rows:  # one oversized row: show its start
                out.append(line[:max(budget - size - 1, 0)] + "…")
                emitted += 1
            else:
                pending = 1
            for _ in cur:
                if pending >= _SQL_EXTRA_ROWS:
                    more = True
                    break
                pending += 1
            break
        out.append(line)
        size += 1 + len(line)
        emitted += 1
    if cut:
        out.append(f"… truncated ({pending}{'+' if more else ''} more rows)")
    return "\n".join(out)


def run_sql(statement: str) -> str:
    try:
        result = _run(statement)
    except (sqlite3.Error, ValueError, SqlTimeout) as e:
        if isinstance(e, sqlite3.OperationalError) and "unable to open" in str(e):
            raise
        result = f"{ERROR_PREFIX}{e}"
    access.log("sql", statement)
    return result
