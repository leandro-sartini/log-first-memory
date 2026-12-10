"""Access log: every lookup leaves one row saying who asked and what was used."""
import os
from datetime import datetime, timezone

from . import db


def caller_session() -> str:
    return os.environ.get("CLAUDE_CODE_SESSION_ID", "")


def log(tool: str, query: str, hit_session_id: str | None = None,
        seq_from: int | None = None, seq_to: int | None = None, used: int = 0) -> None:
    if os.environ.get("LOG_FIRST_MEMORY_DREAMER") == "1":
        return
    try:
        conn = db.connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO access_log(ts, session_id_caller, tool, query, "
                    "hit_session_id, seq_from, seq_to, used) VALUES(?,?,?,?,?,?,?,?)",
                    (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     caller_session(), tool, query, hit_session_id, seq_from, seq_to, used))
        finally:
            conn.close()
    except Exception:  # a lookup must not fail because logging failed
        pass
