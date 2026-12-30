"""Turns Claude Code transcript rows into events."""

import json
from pathlib import Path

from .. import config, paths
from . import common

NAME = "claude-code"

CONVERSATION = ("user", "assistant", "system")
SKIPPED = (
    "api-request",
    "api-request-blob",
    "file-history-snapshot",
    "mode",
    "queue-operation",
)
# User-type rows whose text is harness output, not something the human typed.
_NOT_TYPED = (
    "<bash-stdout>",
    "<bash-stderr>",
    "<bash-input>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<command-name>",
    "<command-message>",
    "<system-reminder>",
    "<task-notification>",
)


def _flatten(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict)
            and b.get("type") == "text"
            and isinstance(b.get("text"), str)
        )
    return ""


def classify(row: dict) -> list[dict]:
    """Zero or more event dicts (kind, speaker, tool, text, block) for one row."""
    typ = row.get("type")
    if typ not in CONVERSATION:
        return []
    out = []

    def add(block, kind, speaker, text, tool=None):
        if text:
            out.append(
                {
                    "kind": kind,
                    "speaker": speaker,
                    "tool": tool,
                    "text": text,
                    "block": block,
                }
            )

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
                speaker = (
                    "tool" if text.lstrip().startswith(_NOT_TYPED) else typed_speaker
                )
                add(i, "user_text", speaker, text)
            elif bt == "tool_result":
                add(i, "tool_result", "tool", _flatten(b.get("content")))
        else:
            if bt == "text":
                add(i, "assistant_text", "agent", b.get("text") or "")
            elif bt == "thinking":
                add(i, "thinking", "agent", b.get("thinking") or "")
            elif bt == "tool_use":
                add(
                    i,
                    "tool_use",
                    "agent",
                    json.dumps(b.get("input")),
                    tool=b.get("name"),
                )
    return out


def _parser(project: str, session: str):
    """A parse function for one transcript file. It remembers the first cwd it sees."""
    state = {"cwd": None}

    def parse(line: bytes, offset: int):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return [], 0
        if not isinstance(row, dict):
            return [], 0
        if row.get("type") not in CONVERSATION + SKIPPED:
            return [], 1
        state["cwd"] = state["cwd"] or row.get("cwd")
        return [
            {
                "session": session,
                "project": project,
                "cwd": state["cwd"],
                "agent": NAME,
                "ts": row.get("timestamp"),
                "uuid": row.get("uuid"),
                "sidechain": row.get("isSidechain"),
                **ev,
            }
            for ev in classify(row)
        ], 0

    return parse


def _ingest(conn, path: Path, cfg: dict) -> tuple[int, int]:
    """Returns (new events, unclassified rows); unclassified is -1 for a file that is
    deliberately ignored (the dreamer's own transcripts)."""
    path = Path(path)
    project = path.parent.name
    if project == paths.project_slug(str(paths.dreamer_cwd())):
        return 0, -1
    session = path.stem
    # A project folder can be a symlink to another one. The archive copy goes under the
    # real folder, so one transcript never gets one copy per alias.
    return common.ingest_file(
        conn,
        path,
        cfg,
        _parser(project, session),
        (path.parent.resolve().name, session),
    )


def ingest_file(conn, path: Path) -> int:
    """New events written from one transcript file."""
    return _ingest(conn, Path(path), config.load())[0]


def _transcripts(root: Path) -> list[Path]:
    """Every transcript under root once, even when project folders are symlinks to each
    other. The path through the real folder wins over the path through a symlink."""
    unique: dict[Path, Path] = {}
    for path in sorted(
        root.glob("*/*.jsonl"), key=lambda p: (p.parent.is_symlink(), p)
    ):
        unique.setdefault(path.resolve(), path)
    return sorted(unique.values())


def ingest_all(
    conn, only_changed: bool = False, root: Path | None = None, progress=None
) -> dict:
    """Ingest every transcript under root (default: the Claude Code projects folder)."""
    cfg = config.load()
    root = Path(root) if root else paths.transcripts_root()
    return common.run_all(
        conn,
        _transcripts(root),
        lambda p: _ingest(conn, p, cfg),
        progress,
        only_changed,
    )
