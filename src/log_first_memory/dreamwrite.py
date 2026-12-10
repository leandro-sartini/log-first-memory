"""Validated writes for the dreamer. Each returns a one-line confirmation."""
from datetime import datetime

from . import cache, db, refs, rules

SUMMARY_MAX = 600


def _connect():
    return db.connect()


def summary(session: str, text: str, now: datetime | None = None) -> str:
    text = (text or "").strip()
    if not text:
        raise ValueError("summary text is empty")
    if len(text) > SUMMARY_MAX:
        raise ValueError(f"summary is {len(text)} characters, the limit is {SUMMARY_MAX}")
    conn = _connect()
    try:
        sid = _session(conn, session)
        with conn:
            conn.execute("INSERT INTO summaries(session_id, summary, created_at) VALUES(?,?,?) "
                         "ON CONFLICT(session_id) DO UPDATE SET summary=excluded.summary, "
                         "created_at=excluded.created_at",
                         (sid, text, cache._iso(cache._now(now))))
        return f"summary saved for s:{sid[:8]}"
    finally:
        conn.close()


def _session(conn, session: str) -> str:
    try:
        sid = refs.resolve_session(conn, session)
    except LookupError as e:
        raise ValueError(str(e)) from None
    if conn.execute("SELECT COALESCE(is_dreamer, 0) FROM sessions WHERE id=?",
                    (sid,)).fetchone()[0]:
        raise ValueError("that session belongs to the dreamer")
    return sid


def fact(text: str, refs_: list[str], scope: str, now: datetime | None = None) -> str:
    if not (text or "").strip():
        raise ValueError("fact text is empty")
    if not refs_:
        raise ValueError("a fact needs at least one reference")
    conn = _connect()
    try:
        found = cache.candidates(conn, cache._now(now))
        covered = False
        for ref in refs_:
            sid, seq, _ = cache._resolve_ref(conn, ref)
            covered = covered or any(c.session_id == sid and c.seq_from <= seq <= c.seq_to
                                     for c in found)
        if not covered:
            raise ValueError("no promotion candidate covers these refs")
        return f"fact {cache.add_fact(conn, text, refs_, scope, now)} pinned"
    finally:
        conn.close()


def supersede(old_ref: str, new_ref: str, note: str, now: datetime | None = None) -> str:
    conn = _connect()
    try:
        replaced = cache.supersede(conn, old_ref, new_ref, note, now)
        if replaced:
            cache.write_hot(conn)
        return f"{old_ref} superseded by {new_ref}; {len(replaced)} pinned facts replaced"
    finally:
        conn.close()


def propose_rule(ref: str, text: str | None = None, matches: int | None = None,
                 standing: bool = False, scope: str = "global",
                 now: datetime | None = None) -> str:
    conn = _connect()
    try:
        rid, status = rules.propose(conn, ref, text, matches, standing, scope, now)
        return f"rule {rid} is {status}"
    finally:
        conn.close()


def touch(cache_id: int, session: str, now: datetime | None = None) -> str:
    conn = _connect()
    try:
        if conn.execute("SELECT 1 FROM cache WHERE id=?", (cache_id,)).fetchone() is None:
            raise ValueError(f"no cache entry with id {cache_id}")
        sid = _session(conn, session)
        cache.touch(conn, cache_id, sid, now)
        return f"entry {cache_id} touched by s:{sid[:8]}"
    finally:
        conn.close()


def retire_suggest(rule_id: int, now: datetime | None = None) -> str:
    conn = _connect()
    try:
        marked = rules.retire_suggest(conn, rule_id, now)
        return (f"rule {rule_id} suggested for retirement" if marked
                else f"rule {rule_id} is still in use; nothing marked")
    finally:
        conn.close()
