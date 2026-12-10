"""recall init and recall doctor."""
import json
import os
import shutil
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import cache, config, db, ingest, paths

FTS5_MISSING = ("This Python's SQLite has no FTS5 support; log-first-memory needs it. "
                "Try a python.org or Homebrew Python.")
DEFAULT_RETENTION_DAYS = 30


def init() -> int:
    if not db.FTS5_AVAILABLE():
        print(FTS5_MISSING, file=sys.stderr)
        return 1
    conn = db.connect()
    inbox = paths.inbox_dir()
    inbox.mkdir(exist_ok=True)
    os.chmod(inbox, 0o700)
    try:
        now = datetime.now(timezone.utc).strftime(cache._TS_FORMAT)
        for key in ("installed_at", "dreamed_through"):
            if db.get_meta(conn, key) is None:
                db.set_meta(conn, key, now)
        result = ingest.ingest_all_sources(
            conn, progress=lambda n: print(f"progress: {n} files ingested", flush=True))
        cache.write_hot(conn)
        sessions = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
        events = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    finally:
        conn.close()
    print(f"initialised: {sessions} sessions, {events} events "
          f"({result['events']} new from {result['files']} files, "
          f"{result['unclassified']} unclassified rows"
          + (f", {result['failed']} files failed; run recall init again" if result["failed"]
             else "") + ")")
    return 0


def _data_dir() -> Path:
    return Path(os.environ.get("LOG_FIRST_MEMORY_HOME") or Path.home() / ".log-first-memory")


def _mode(path: Path) -> int | None:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None


def _retention_days() -> int:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    settings = (Path(base) if base else Path.home() / ".claude") / "settings.json"
    try:
        value = json.loads(settings.read_text(encoding="utf-8")).get("cleanupPeriodDays")
    except (OSError, ValueError, AttributeError):
        return DEFAULT_RETENTION_DAYS
    return value if isinstance(value, int) and not isinstance(value, bool) \
        else DEFAULT_RETENTION_DAYS


def _database_checks(db_file: Path) -> list[tuple[str, bool, str]]:
    if not db_file.exists():
        return [("database", False, "not initialised: run recall init"),
                ("unclassified", True, "no database yet")]
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5)
        try:
            counts = [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                      for t in ("sessions", "events", "summaries")]
            row = conn.execute("SELECT value FROM meta WHERE key='unclassified_seen'"
                               ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        return [("database", False, f"cannot read the database: {e}"),
                ("unclassified", True, "unknown")]
    return [("database", True, f"{counts[0]} sessions, {counts[1]} events, "
                               f"{counts[2]} summaries"),
            ("unclassified", True, f"{row[0] if row else 0} rows of unknown type seen "
                                   "at ingest (they are skipped, not stored)")]


def _dreamer_check(cfg: dict) -> tuple[str, bool, str]:
    cmd = cfg.get("dreamer_cmd")
    exe = cmd[0] if isinstance(cmd, list) and cmd and isinstance(cmd[0], str) else None
    if exe and shutil.which(exe):
        return ("dreamer", True, f"{exe} found on PATH")
    return ("dreamer", True,
            f"warning: {exe or 'the dreamer command'} is not on PATH. Summaries, pinned "
            "facts and rule proposals need a dreamer command (dreamer_cmd in config.json); "
            "search works without it")


def _sources_check(cfg: dict) -> tuple[str, bool, str]:
    parts, ok, warn = [], True, False
    for fmt, path in ingest.configured_sources(cfg):
        if fmt not in ingest.ADAPTERS:
            parts.append(f"{fmt} (unknown format)")
            ok = False
        elif fmt != "claude-code" and not path:
            parts.append(f"{fmt} (no path)")
            ok = False
        elif path and not Path(path).expanduser().exists():
            parts.append(f"{fmt}: {path} (missing)")
            warn = True
        else:
            parts.append(f"{fmt}: {path}" if path else fmt)
    text = "; ".join(parts) or "none configured"
    return ("sources", ok, f"warning: {text}" if ok and warn else text)


def check() -> list[tuple[str, bool, str]]:
    """(name, ok, message) per check. Reads only; never creates or changes anything."""
    version = ".".join(map(str, sys.version_info[:3]))
    out = [("python", sys.version_info >= (3, 10), f"Python {version} (needs >= 3.10)"),
           ("fts5", db.FTS5_AVAILABLE(), "SQLite FTS5 available" if db.FTS5_AVAILABLE()
            else FTS5_MISSING)]
    home = _data_dir()
    dir_mode, db_mode = _mode(home), _mode(home / "memory.db")
    problems = [f"{name} is {oct(m)[2:]}, expected {want}"
                for name, m, want in (("data dir", dir_mode, "700"),
                                      ("database", db_mode, "600"))
                if m is not None and oct(m)[2:] != want]
    out.append(("permissions", not problems,
                "; ".join(problems) or ("data dir 700, database 600"
                                        if dir_mode is not None else "no data dir yet")))
    cfg = config.load() if home.is_dir() else config.DEFAULTS  # load() would create home
    root = paths.transcripts_root()
    if root.is_dir():
        n = len(list(root.glob("*/*.jsonl")))
        out.append(("transcripts", True, f"{root} holds {n} transcripts"))
    else:
        out.append(("transcripts", True,
                    f"warning: Claude Code transcripts were not found at {root}; "
                    "other sources still work"))
    out += _database_checks(home / "memory.db")
    out.append(_dreamer_check(cfg))
    out.append(_sources_check(cfg) if home.is_dir()
               else ("sources", True, "no data dir yet"))
    if root.is_dir():
        days = _retention_days()
        out.append(("retention", True,
                    f"Claude Code keeps transcripts for {days} days (cleanupPeriodDays); "
                    "older ones are gone unless log-first-memory archived them"))
    return out


def report() -> int:
    results = check()
    for name, ok, message in results:
        status = "FAIL" if not ok else "warn" if message.startswith("warning:") else "ok  "
        print(f"{status} {name}: {message}")
    return 1 if any(not ok for name, ok, _ in results if name in ("python", "fts5")) else 0
