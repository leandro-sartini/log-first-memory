"""SessionStart and SessionEnd hooks. Their return value is what the model sees."""
import os
from datetime import datetime, timezone
from pathlib import Path

from . import cache, db, dream, ingest, paths, rules

NOT_INITIALISED = "log-first-memory is installed but not initialised. Run: recall init"
OUTPUT_CAP = 9900


def _is_dreamer() -> bool:
    return os.environ.get("LOG_FIRST_MEMORY_DREAMER") == "1"


def _spawn_if_due(conn) -> None:
    if dream.is_due(conn, datetime.now(timezone.utc)):
        dream.spawn_detached()


def session_start(payload: dict) -> str:
    if _is_dreamer():
        return ""
    if not paths.db_path().exists():
        return NOT_INITIALISED
    cwd = payload.get("cwd")
    conn = db.connect()
    try:
        try:
            ingest.get("claude-code").ingest_all(conn, only_changed=True)
        except Exception:
            pass  # a failed catch-up must not hide the pinned block
        try:
            _spawn_if_due(conn)
        except Exception:
            pass
        text = cache.render(conn, project=paths.project_slug(cwd) if isinstance(cwd, str)
                            else None)
        pending = rules.pending_count(conn)
    finally:
        conn.close()
    if not pending:
        return text[:OUTPUT_CAP]
    line = (f"{pending} rule proposal(s) are waiting for the user's decision. "
            "Tell the user to type /log-first-memory:rules to see them")
    return text[:OUTPUT_CAP - len(line) - 1] + "\n" + line


def session_end(payload: dict) -> None:
    if _is_dreamer() or not paths.db_path().exists():
        return
    conn = db.connect()
    try:
        transcript = payload.get("transcript_path")
        if isinstance(transcript, str) and Path(transcript).is_file():
            ingest.get("claude-code").ingest_file(conn, Path(transcript))
        _spawn_if_due(conn)
    finally:
        conn.close()
