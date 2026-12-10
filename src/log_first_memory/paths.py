"""Data directory, file locations and the project slug."""
import os
import re
from pathlib import Path


def home() -> Path:
    p = Path(os.environ.get("LOG_FIRST_MEMORY_HOME") or Path.home() / ".log-first-memory")
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def db_path() -> Path:
    return home() / "memory.db"


def hot_path() -> Path:
    return home() / "hot.md"


def config_path() -> Path:
    return home() / "config.json"


def inbox_dir() -> Path:
    return home() / "inbox"


def archive_dir() -> Path:
    return home() / "archive"


def dreamer_cwd() -> Path:
    return home() / "dreamer"


def transcripts_override() -> bool:
    return bool(os.environ.get("LOG_FIRST_MEMORY_TRANSCRIPTS"))


def transcripts_root() -> Path:
    override = os.environ.get("LOG_FIRST_MEMORY_TRANSCRIPTS")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "projects"


def project_slug(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)
