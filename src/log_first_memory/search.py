"""Ranked full-text search over the event log."""
import os
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from . import access, db, paths, refs

FALLBACK_NOTICE = "no matches in this project; showing all projects"
PARTIAL_NOTICE = "no event has all the words; showing partial matches"
_CANDIDATES = 50
_SNIPPET_MAX = 200
_SPEAKER_WEIGHT = {"user": 1.5, "agent": 1.0, "tool": 0.7}


@dataclass
class Hit:
    session_id: str
    seq: int
    ts: str
    speaker: str
    kind: str
    project: str
    snippet: str
    superseded_by: str | None
    score: float


def _tokens(text: str) -> list[str]:
    cleaned = "".join(" " if unicodedata.category(c) == "Cc" else c
                      for c in text.replace('"', ""))
    return cleaned.split()


def to_match(text: str) -> str:
    return " ".join(f'"{t}"' for t in _tokens(text))


def to_match_any(text: str) -> str:
    return " OR ".join(f'"{t}"' for t in _tokens(text))


def score(bm25: float, age_days: float, speaker: str) -> float:
    recency = 1 / (1 + max(age_days, 0.0) / 90)
    return (-bm25) * recency * _SPEAKER_WEIGHT.get(speaker, 1.0)


def _parse_ts(ts: str) -> datetime | None:
    try:
        return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _default_project(conn) -> str:
    caller = access.caller_session()
    if caller:
        row = conn.execute("SELECT project FROM sessions WHERE id=?", (caller,)).fetchone()
        if row and row["project"]:
            return row["project"]
    return paths.project_slug(os.getcwd())


def _query(conn, match, project, include_bulk, speaker, since) -> list[Hit]:
    try:
        return _run_query(conn, match, project, include_bulk, speaker, since)
    except sqlite3.OperationalError:  # a MATCH expression SQLite rejects means no hits
        return []


def _run_query(conn, match, project, include_bulk, speaker, since) -> list[Hit]:
    fts = "events_fts_all" if include_bulk else "events_fts"
    sql = (f"SELECT e.session_id, e.seq, e.ts, e.speaker, e.kind, s.project, "
           f"snippet({fts}, 0, '', '', '…', 32) AS snip, bm25({fts}) AS rank, "
           f"(SELECT p.new_session_id || '#' || p.new_seq || char(9) || COALESCE(p.note, '') "
           f" FROM supersessions p WHERE p.old_session_id=e.session_id AND p.old_seq=e.seq "
           f" ORDER BY p.created_at DESC, p.rowid DESC LIMIT 1) AS sup "
           f"FROM {fts} JOIN events e ON e.id = {fts}.rowid "
           f"LEFT JOIN sessions s ON s.id = e.session_id WHERE {fts} MATCH ?")
    args: list = [match]
    if project is not None:
        sql += " AND s.project = ?"
        args.append(project)
    if speaker:
        sql += " AND e.speaker = ?"
        args.append(speaker)
    if since:
        sql += " AND e.ts >= ?"
        args.append(since)
    sql += f" ORDER BY rank LIMIT {_CANDIDATES}"
    hits = []
    ranks = []
    for r in conn.execute(sql, args):
        sup = None
        if r["sup"]:
            ref, note = r["sup"].split("\t", 1)
            sid, seq = ref.split("#")
            sup = refs.format_ref(sid, int(seq)) + (f": {note}" if note else "")
        snippet = " ".join((r["snip"] or "").split())
        if len(snippet) > _SNIPPET_MAX:
            snippet = snippet[:_SNIPPET_MAX - 1] + "…"
        hits.append(Hit(r["session_id"], r["seq"], r["ts"], r["speaker"], r["kind"],
                        r["project"] or "", snippet, sup, 0.0))
        ranks.append(r["rank"])
    # Recency is measured from the newest candidate, so old-but-close matches still order.
    stamps = [_parse_ts(h.ts) for h in hits]
    newest = max((t for t in stamps if t), default=None)
    for h, then, rank in zip(hits, stamps, ranks):
        age = (newest - then).total_seconds() / 86400 if newest and then else 0.0
        h.score = score(rank, age, h.speaker)
    return hits


def _scoped(conn, match, scope, may_widen, include_bulk, speaker, since):
    hits = _query(conn, match, scope, include_bulk, speaker, since)
    if not hits and scope is not None and may_widen:
        hits = _query(conn, match, None, include_bulk, speaker, since)
        return hits, FALLBACK_NOTICE if hits else None
    return hits, None


def search_with_notice(text: str, project: str | None = None, all_projects: bool = False,
                       include_bulk: bool = False, speaker: str | None = None,
                       since: str | None = None, limit: int = 10) -> tuple[list[Hit], str | None]:
    match = to_match(text)
    hits: list[Hit] = []
    notice = None
    if match:
        conn = db.connect(readonly=True)
        try:
            scope = None if all_projects else (project or _default_project(conn))
            hits, notice = _scoped(conn, match, scope, project is None, include_bulk,
                                   speaker, since)
            any_match = to_match_any(text)
            if not hits and any_match != match:
                hits, widened = _scoped(conn, any_match, scope, project is None,
                                        include_bulk, speaker, since)
                notice = "\n".join([PARTIAL_NOTICE] + ([widened] if widened else [])) \
                    if hits else None
        finally:
            conn.close()
        hits.sort(key=lambda h: h.score, reverse=True)
        hits = hits[:limit]
    access.log("search", text)
    return hits, notice


def search(text: str, project: str | None = None, all_projects: bool = False,
           include_bulk: bool = False, speaker: str | None = None,
           since: str | None = None, limit: int = 10) -> list[Hit]:
    return search_with_notice(text, project, all_projects, include_bulk,
                              speaker, since, limit)[0]


def _summaries(session_ids) -> dict[str, str]:
    if not session_ids:
        return {}
    conn = db.connect(readonly=True)
    try:
        marks = ",".join("?" * len(session_ids))
        return {r[0]: r[1] for r in conn.execute(
            f"SELECT session_id, summary FROM summaries WHERE session_id IN ({marks})",
            list(session_ids))}
    finally:
        conn.close()


def format_hits(hits: list[Hit], notice: str | None = None) -> str:
    out = [notice] if notice else []
    if not hits:
        out.append("no matches")
        return "\n".join(out)
    summaries = _summaries({h.session_id for h in hits})
    seen = set()
    for h in hits:
        out.append(f"{refs.format_ref(h.session_id, h.seq)}  {h.ts[:10]}  {h.speaker}  {h.snippet}")
        if h.superseded_by:
            out.append(f"    superseded by {h.superseded_by}")
        if h.session_id not in seen:
            seen.add(h.session_id)
            if summaries.get(h.session_id):
                out.append("    summary: " + " ".join(summaries[h.session_id].split()))
    return "\n".join(out)
