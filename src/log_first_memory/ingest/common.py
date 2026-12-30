"""Format-independent ingest: one write transaction per file, byte-offset resume,
sequence numbers, bulk marking, session rows, search index rows and the archive copy.

An adapter supplies a parse function: parse(line, offset) -> (events, skipped) for one
complete line of bytes, where offset is the byte position of the line start in the file. Each event is a dict with session, project, cwd, agent, ts,
uuid, block, kind, speaker, tool, text and sidechain. The adapter decides what an event
is; this module decides how it is stored.
"""

import glob
import gzip
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from .. import db, paths


def _archive_path(project: str, session: str) -> Path:
    return paths.archive_dir() / project / f"{session}.jsonl.gz"


STALE_TMP_SECONDS = 600


def _drop_stale_tmp(dest: Path) -> None:
    """Remove partial copies left by a run that was killed, for example by a hook timeout."""
    for tmp in dest.parent.glob(f"{glob.escape(dest.name)}.*.tmp"):
        try:
            if time.time() - tmp.stat().st_mtime > STALE_TMP_SECONDS:
                tmp.unlink()
        except OSError:
            pass


def _archive(path: Path, project: str, session: str) -> bool:
    """Write a compressed copy of the transcript. Never raises: the log rows are already
    committed, and a failed copy is retried on the next ingest of this file."""
    dest = _archive_path(project, session)
    tmp = None
    try:
        for d in (dest.parent.parent, dest.parent):
            d.mkdir(exist_ok=True)
            os.chmod(d, 0o700)
        _drop_stale_tmp(dest)
        # A unique temp name per process: two ingests of one file must not share it.
        fd, tmp = tempfile.mkstemp(
            prefix=dest.name + ".", suffix=".tmp", dir=dest.parent
        )
        with (
            open(path, "rb") as src,
            os.fdopen(fd, "wb") as raw,
            gzip.GzipFile(fileobj=raw, mode="wb", filename="", compresslevel=6) as out,
        ):
            shutil.copyfileobj(src, out)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
        return True
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def _in_inbox(path: Path) -> bool:
    """Files in the inbox are already a private copy owned by this tool; archiving them
    would only duplicate them."""
    try:
        return paths.inbox_dir().resolve() in path.resolve().parents
    except OSError:
        return False


def _archive_stale(path: Path, project: str, session: str) -> bool:
    try:
        return _archive_path(project, session).stat().st_mtime < path.stat().st_mtime
    except OSError:
        return True


def ingest_file(
    conn, path, cfg: dict, parse, archive_key: tuple[str, str]
) -> tuple[int, int]:
    """Returns (new events, skipped rows). One write transaction covers the position, the
    sequence numbers and the inserts, so two processes on one file take turns."""
    path = Path(path)
    with open(path, "rb") as f:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            done = _ingest_locked(conn, f, path, cfg, parse)
    project, session = archive_key
    if (
        cfg["archive_transcripts"]
        and not _in_inbox(path)
        and (done is not None or _archive_stale(path, project, session))
    ):
        _archive(path, project, session)
    if done is None:  # nothing new since the last run
        return 0, 0
    return done


def _ingest_locked(conn, f, path: Path, cfg: dict, parse):
    """(new events, skipped rows), or None when the file has nothing new."""
    new_events = skipped = 0
    st = os.fstat(f.fileno())
    state = conn.execute(
        "SELECT byte_offset FROM ingest_state WHERE source_path=?", (str(path),)
    ).fetchone()
    offset = state[0] if state else 0
    if offset > st.st_size:  # truncated or replaced: start over, uuids dedupe
        offset = 0
    if state and offset == st.st_size:
        return None
    f.seek(offset)
    seqs: dict[str, int] = {}
    sessions: dict[str, dict] = {}
    for line in f:
        if not line.endswith(b"\n"):
            break  # partial last line: leave it for the next run
        events, skip = parse(line, offset)
        offset += len(line)
        skipped += skip
        for ev in events:
            sid = ev["session"]
            if sid not in seqs:
                seqs[sid] = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM events WHERE session_id=?",
                    (sid,),
                ).fetchone()[0]
            bulk = int(
                ev["kind"] in ("tool_result", "thinking")
                or len(ev["text"]) > cfg["bulk_chars"]
            )
            cur = conn.execute(
                "INSERT INTO events(session_id, seq, ts, uuid, block, kind, "
                "speaker, tool, text, bulk, sidechain) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(uuid, block) DO NOTHING",
                (
                    sid,
                    seqs[sid] + 1,
                    ev["ts"],
                    ev["uuid"],
                    ev["block"],
                    ev["kind"],
                    ev["speaker"],
                    ev["tool"],
                    ev["text"],
                    bulk,
                    int(bool(ev["sidechain"])),
                ),
            )
            if cur.rowcount == 0:
                continue
            seqs[sid] += 1
            new_events += 1
            sessions.setdefault(sid, ev)
            if not bulk:
                conn.execute(
                    "INSERT INTO events_fts(rowid, text) VALUES (?, ?)",
                    (cur.lastrowid, ev["text"]),
                )
            conn.execute(
                "INSERT INTO events_fts_all(rowid, text) VALUES (?, ?)",
                (cur.lastrowid, ev["text"]),
            )
    for sid, ev in sessions.items():
        conn.execute(
            "INSERT OR IGNORE INTO sessions(id, project, cwd, source_path, agent, name) "
            "VALUES(?,?,?,?,?,?)",
            (sid, ev["project"], ev["cwd"], str(path), ev["agent"], ev.get("name")),
        )
        conn.execute(
            "UPDATE sessions SET cwd=COALESCE(cwd, ?), "
            "started_at=(SELECT MIN(ts) FROM events WHERE session_id=?), "
            "ended_at=(SELECT MAX(ts) FROM events WHERE session_id=?), "
            "event_count=(SELECT COUNT(*) FROM events WHERE session_id=?) WHERE id=?",
            (ev["cwd"], sid, sid, sid, sid),
        )
    conn.execute(
        "INSERT INTO ingest_state(source_path, byte_offset, mtime) VALUES(?,?,?) "
        "ON CONFLICT(source_path) DO UPDATE SET byte_offset=excluded.byte_offset, "
        "mtime=excluded.mtime",
        (str(path), offset, st.st_mtime),
    )
    return new_events, skipped


def unchanged(conn, path: Path) -> bool:
    row = conn.execute(
        "SELECT mtime FROM ingest_state WHERE source_path=?", (str(path),)
    ).fetchone()
    try:
        return row is not None and row[0] == os.stat(path).st_mtime
    except OSError:
        return True


def run_all(conn, files, ingest_one, progress=None, only_changed: bool = False) -> dict:
    """Ingest each file with ingest_one(path) -> (new events, skipped rows), where skipped
    < 0 means the file is deliberately ignored. progress(files) is called every 50 files;
    only_changed skips files whose mtime matches the last ingest."""
    files_done = events = skipped = failed = 0
    for path in files:
        if only_changed and unchanged(conn, path):
            continue
        try:
            n, u = ingest_one(path)
        except OSError:  # vanished or unreadable: skip it, keep going
            continue
        except sqlite3.Error:  # rolled back, offset unchanged: retried on the next run
            failed += 1
            continue
        if u < 0:
            continue
        files_done += 1
        events += n
        skipped += u
        if progress and files_done % 50 == 0:
            progress(files_done)
    if skipped:
        db.set_meta(
            conn,
            "unclassified_seen",
            str(int(db.get_meta(conn, "unclassified_seen", "0")) + skipped),
        )
    return {
        "files": files_done,
        "events": events,
        "unclassified": skipped,
        "failed": failed,
    }
