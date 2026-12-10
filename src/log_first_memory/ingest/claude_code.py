"""Turns Claude Code transcript rows into events."""
import gzip
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .. import config, db, paths

CONVERSATION = ("user", "assistant", "system")
SKIPPED = ("api-request", "api-request-blob", "file-history-snapshot", "mode",
           "queue-operation")
# User-type rows whose text is harness output, not something the human typed.
_NOT_TYPED = ("<bash-stdout>", "<bash-stderr>", "<bash-input>", "<local-command-stdout>",
              "<local-command-stderr>", "<command-name>", "<command-message>",
              "<system-reminder>", "<task-notification>")


def _flatten(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text"
                         and isinstance(b.get("text"), str))
    return ""


def classify(row: dict) -> list[dict]:
    """Zero or more event dicts (kind, speaker, tool, text, block) for one row."""
    typ = row.get("type")
    if typ not in CONVERSATION:
        return []
    out = []

    def add(block, kind, speaker, text, tool=None):
        if text:
            out.append({"kind": kind, "speaker": speaker, "tool": tool,
                        "text": text, "block": block})

    if typ == "system":
        content = row.get("content")
        if content is None and isinstance(row.get("message"), dict):
            content = row["message"].get("content")
        add(0, "system", "agent", _flatten(content))
        return out

    msg = row.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []
    if row.get("isMeta"):
        typed_speaker = "tool"
    elif row.get("isCompactSummary") or row.get("isSidechain"):
        typed_speaker = "agent"
    else:
        typed_speaker = "user"
    for i, b in enumerate(content):
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if typ == "user":
            if bt == "text":
                text = b.get("text") or ""
                speaker = "tool" if text.lstrip().startswith(_NOT_TYPED) else typed_speaker
                add(i, "user_text", speaker, text)
            elif bt == "tool_result":
                add(i, "tool_result", "tool", _flatten(b.get("content")))
        else:
            if bt == "text":
                add(i, "assistant_text", "agent", b.get("text") or "")
            elif bt == "thinking":
                add(i, "thinking", "agent", b.get("thinking") or "")
            elif bt == "tool_use":
                add(i, "tool_use", "agent", json.dumps(b.get("input")), tool=b.get("name"))
    return out


def _archive_path(project: str, session: str) -> Path:
    return paths.archive_dir() / project / f"{session}.jsonl.gz"


def _archive(path: Path, project: str, session: str) -> bool:
    """Write a compressed copy of the transcript. Never raises: the log rows are already
    committed, and a failed copy is retried on the next ingest of this file."""
    dest = _archive_path(project, session)
    tmp = None
    try:
        for d in (dest.parent.parent, dest.parent):
            d.mkdir(exist_ok=True)
            os.chmod(d, 0o700)
        # A unique temp name per process: two ingests of one file must not share it.
        fd, tmp = tempfile.mkstemp(prefix=dest.name + ".", suffix=".tmp", dir=dest.parent)
        with open(path, "rb") as src, os.fdopen(fd, "wb") as raw, \
                gzip.GzipFile(fileobj=raw, mode="wb", filename="", compresslevel=6) as out:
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


def _archive_stale(path: Path, project: str, session: str) -> bool:
    try:
        return _archive_path(project, session).stat().st_mtime < path.stat().st_mtime
    except OSError:
        return True


def _ingest(conn, path: Path, cfg: dict) -> tuple[int, int]:
    """Returns (new events, unclassified rows)."""
    path = Path(path)
    project = path.parent.name
    if project == paths.project_slug(str(paths.dreamer_cwd())):
        return 0, -1
    session = path.stem
    # One write transaction covers the position, the sequence numbers and the inserts,
    # so two processes on the same file take turns instead of colliding.
    with open(path, "rb") as f:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            done = _ingest_locked(conn, f, path, project, session, cfg)
    if cfg["archive_transcripts"] and (done is not None
                                       or _archive_stale(path, project, session)):
        _archive(path, project, session)
    if done is None:  # nothing new since the last run
        return 0, 0
    return done


def _ingest_locked(conn, f, path: Path, project: str, session: str, cfg: dict):
    """(new events, unclassified rows), or None when the file has nothing new."""
    new_events = unclassified = 0
    cwd = None
    st = os.fstat(f.fileno())
    state = conn.execute("SELECT byte_offset FROM ingest_state WHERE source_path=?",
                         (str(path),)).fetchone()
    offset = state[0] if state else 0
    if offset > st.st_size:  # truncated or replaced: start over, uuids dedupe
        offset = 0
    if state and offset == st.st_size:
        return None
    f.seek(offset)
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE session_id=?",
                       (session,)).fetchone()[0]
    for line in f:
        if not line.endswith(b"\n"):
            break  # partial last line: leave it for the next run
        offset += len(line)
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") not in CONVERSATION + SKIPPED:
            unclassified += 1
            continue
        cwd = cwd or row.get("cwd")
        for ev in classify(row):
            bulk = int(ev["kind"] in ("tool_result", "thinking")
                       or len(ev["text"]) > cfg["bulk_chars"])
            cur = conn.execute(
                "INSERT INTO events(session_id, seq, ts, uuid, block, kind, "
                "speaker, tool, text, bulk, sidechain) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(uuid, block) DO NOTHING",
                (session, seq + 1, row.get("timestamp"), row.get("uuid"), ev["block"],
                 ev["kind"], ev["speaker"], ev["tool"], ev["text"], bulk,
                 int(bool(row.get("isSidechain")))))
            if cur.rowcount == 0:
                continue
            seq += 1
            new_events += 1
            if not bulk:
                conn.execute("INSERT INTO events_fts(rowid, text) VALUES (?, ?)",
                             (cur.lastrowid, ev["text"]))
            conn.execute("INSERT INTO events_fts_all(rowid, text) VALUES (?, ?)",
                         (cur.lastrowid, ev["text"]))
    if new_events:
        conn.execute(
            "INSERT OR IGNORE INTO sessions(id, project, cwd, source_path) VALUES(?,?,?,?)",
            (session, project, cwd, str(path)))
        conn.execute(
            "UPDATE sessions SET cwd=COALESCE(cwd, ?), "
            "started_at=(SELECT MIN(ts) FROM events WHERE session_id=?), "
            "ended_at=(SELECT MAX(ts) FROM events WHERE session_id=?), "
            "event_count=(SELECT COUNT(*) FROM events WHERE session_id=?) WHERE id=?",
            (cwd, session, session, session, session))
    conn.execute(
        "INSERT INTO ingest_state(source_path, byte_offset, mtime) VALUES(?,?,?) "
        "ON CONFLICT(source_path) DO UPDATE SET byte_offset=excluded.byte_offset, "
        "mtime=excluded.mtime", (str(path), offset, st.st_mtime))
    return new_events, unclassified


def ingest_file(conn, path: Path) -> int:
    """New events written from one transcript file."""
    return _ingest(conn, Path(path), config.load())[0]


def _unchanged(conn, path: Path) -> bool:
    row = conn.execute("SELECT mtime FROM ingest_state WHERE source_path=?",
                       (str(path),)).fetchone()
    try:
        return row is not None and row[0] == os.stat(path).st_mtime
    except OSError:
        return True


def ingest_all(conn, root: Path | None = None, progress=None,
               only_changed: bool = False) -> dict:
    """Ingest every transcript under root. progress(files) is called every 50 files;
    only_changed skips files whose mtime matches the last ingest."""
    cfg = config.load()
    root = Path(root) if root else paths.transcripts_root()
    files = events = unclassified = failed = 0
    for path in sorted(root.glob("*/*.jsonl")):
        if only_changed and _unchanged(conn, path):
            continue
        try:
            n, u = _ingest(conn, path, cfg)
        except OSError:  # vanished or unreadable: skip it, keep going
            continue
        except sqlite3.Error:  # rolled back, offset unchanged: retried on the next run
            failed += 1
            continue
        if u < 0:
            continue
        files += 1
        events += n
        unclassified += u
        if progress and files % 50 == 0:
            progress(files)
    if unclassified:
        db.set_meta(conn, "unclassified_seen",
                    str(int(db.get_meta(conn, "unclassified_seen", "0")) + unclassified))
    return {"files": files, "events": events, "unclassified": unclassified,
            "failed": failed}
