"""The neutral format any agent can write: one JSON object per line.

Required: session (string), role (user | agent | tool), text (string).
Optional: ts (ISO 8601), id (stable unique id), kind, tool, project, cwd, agent,
sidechain. See docs/other-agents.md for the full description.
"""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from . import common

NAME = "events-jsonl"

SPEAKERS = {"user": "user", "agent": "agent", "tool": "tool"}
DEFAULT_KIND = {"user": "user_text", "agent": "assistant_text", "tool": "tool_result"}
KINDS = ("user_text", "assistant_text", "tool_result", "tool_use", "thinking")
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_TS_FORMAT)


def _clean(s: str) -> str:
    """Lone surrogates cannot be stored; swap them for a replacement character."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def stored_session_id(agent: str, session: str) -> str:
    """The id a neutral session is stored under: a short hash of agent and session, then the
    session name made safe. The hash keeps pointers unique and keeps a neutral session from
    ever matching a Claude Code session id."""
    agent, session = _clean(agent), _clean(session)
    digest = hashlib.sha1(f"{agent}\0{session}".encode("utf-8")).hexdigest()[:8]
    return f"{digest}.{re.sub(r'[^A-Za-z0-9._-]', '_', session)[:64]}"


def _text_field(row: dict, key: str):
    v = row.get(key)
    return _clean(v) if isinstance(v, str) and v else None


def _timestamp(value) -> str:
    """Normalise to the format Claude Code rows use; anything unreadable means now."""
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime(_TS_FORMAT)
        except ValueError:
            pass
    return _now()


def _parser(path: Path):
    path_text = str(path)
    default_project = path.parent.name

    def parse(line: bytes, offset: int):
        if not line.strip():
            return [], 0
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return [], 1
        if not isinstance(row, dict):
            return [], 1
        session, role, text = (_text_field(row, "session"), row.get("role"),
                               _text_field(row, "text"))
        if session is None or role not in SPEAKERS or text is None:
            return [], 1
        kind = row.get("kind", DEFAULT_KIND[role])
        if kind not in KINDS:
            return [], 1
        agent = _text_field(row, "agent") or "unknown"
        stored = stored_session_id(agent, session)
        rid = row.get("id")
        if isinstance(rid, (str, int)) and not isinstance(rid, bool) and str(rid):
            uuid = f"{stored}/{_clean(str(rid))}"
        else:
            uuid = hashlib.sha1(f"{path_text}:{offset}".encode("utf-8", "replace")).hexdigest()
        return [{
            "session": stored, "name": session,
            "project": _text_field(row, "project") or default_project,
            "cwd": _text_field(row, "cwd"), "agent": agent,
            "ts": _timestamp(row.get("ts")), "uuid": uuid, "block": 0, "kind": kind,
            "speaker": SPEAKERS[role], "tool": _text_field(row, "tool"), "text": text,
            "sidechain": row.get("sidechain") is True}], 0

    return parse


def _ingest(conn, path: Path, cfg: dict) -> tuple[int, int]:
    path = Path(path)
    digest = hashlib.sha1(str(path).encode("utf-8", "replace")).hexdigest()[:8]
    return common.ingest_file(conn, path, cfg, _parser(path),
                              (NAME, f"{path.stem}-{digest}"))


def ingest_file(conn, path: Path) -> int:
    """New events written from one events-jsonl file."""
    return _ingest(conn, Path(path), config.load())[0]


def ingest_all(conn, only_changed: bool = False, root: Path | None = None,
               progress=None) -> dict:
    """Ingest one file, or every *.jsonl under a directory (recursively). The default
    root is the inbox folder in the data directory."""
    from .. import paths
    cfg = config.load()
    root = Path(root) if root else paths.inbox_dir()
    files = [root] if root.is_file() else sorted(root.rglob("*.jsonl"))
    return common.run_all(conn, files, lambda p: _ingest(conn, p, cfg), progress,
                          only_changed)
