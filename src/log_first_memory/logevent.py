"""recall log: append one event, in the events-jsonl format, to the inbox folder."""
import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path

from . import paths, refs
from .ingest import events_jsonl


def _safe(part: str) -> str:
    """A file or folder name made only of [A-Za-z0-9._-], never empty or all dots."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", part)[:120]
    return cleaned if cleaned.strip(".") else "_" + cleaned


def _private_dir(path: Path) -> None:
    path.mkdir(exist_ok=True)
    os.chmod(path, 0o700)


def _append(path: Path, line: bytes) -> None:
    """One O_APPEND write per event, so concurrent writers never interleave lines. A file
    that does not end in a newline gets one first."""
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        size = os.fstat(fd).st_size
        # An earlier writer that died mid-line must not swallow this event.
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line
        view = memoryview(line)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def log_event(conn, session: str, role: str, text: str, agent: str = "unknown",
              tool: str | None = None, project: str | None = None,
              ts: str | None = None) -> str:
    """Write the event, ingest its file, and return the pointer of the new event."""
    if not text.strip():
        raise ValueError("no text to log: give it as an argument or on standard input")
    if not session.strip():
        raise ValueError("--session must not be empty")
    if ts is not None:
        try:
            datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("--ts must be ISO 8601, for example 2026-03-04T05:06:07Z") from None
    event_id = uuid.uuid4().hex
    obj = {"id": event_id, "session": session, "role": role, "text": text, "agent": agent}
    for key, value in (("tool", tool), ("project", project), ("ts", ts)):
        if value:
            obj[key] = value
    inbox = paths.inbox_dir()
    folder = inbox / _safe(agent)
    _private_dir(inbox)
    _private_dir(folder)
    path = folder / f"{_safe(session)}.jsonl"
    _append(path, (json.dumps(obj) + "\n").encode("utf-8"))
    events_jsonl.ingest_file(conn, path)
    row = conn.execute("SELECT session_id, seq FROM events WHERE uuid=?",
                       (f"{events_jsonl.stored_session_id(agent or 'unknown', session)}/{event_id}",)).fetchone()
    if row is None:
        raise ValueError("the event was written but could not be ingested")
    return refs.format_ref(row[0], row[1])
