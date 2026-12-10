"""SQLite connection and schema."""
import os
import sqlite3

from . import paths

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
    id TEXT PRIMARY KEY, project TEXT, cwd TEXT, started_at TEXT, ended_at TEXT,
    event_count INTEGER, source_path TEXT, is_dreamer INTEGER DEFAULT 0,
    agent TEXT NOT NULL DEFAULT 'claude-code', name TEXT);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, session_id TEXT, seq INTEGER, ts TEXT, uuid TEXT,
    block INTEGER, kind TEXT, speaker TEXT, tool TEXT, text TEXT,
    bulk INTEGER, sidechain INTEGER,
    UNIQUE(uuid, block), UNIQUE(session_id, seq));
CREATE TABLE IF NOT EXISTS ingest_state(
    source_path TEXT PRIMARY KEY, byte_offset INTEGER, mtime REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts
    USING fts5(text, content='events', content_rowid='id');
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts_all
    USING fts5(text, content='events', content_rowid='id');
CREATE TABLE IF NOT EXISTS summaries(
    session_id TEXT PRIMARY KEY, summary TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS access_log(
    id INTEGER PRIMARY KEY, ts TEXT, session_id_caller TEXT, tool TEXT, query TEXT,
    hit_session_id TEXT, seq_from INTEGER, seq_to INTEGER, used INTEGER);
CREATE TABLE IF NOT EXISTS supersessions(
    old_session_id TEXT, old_seq INTEGER, new_session_id TEXT, new_seq INTEGER,
    note TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS cache(
    id INTEGER PRIMARY KEY, kind TEXT, scope TEXT, text TEXT, source_refs TEXT,
    hits INTEGER DEFAULT 0, last_hit_at TEXT, status TEXT, created_at TEXT, approved_at TEXT);
CREATE TABLE IF NOT EXISTS cache_touch(
    cache_id INTEGER, session_id TEXT, ts TEXT, UNIQUE(cache_id, session_id));
CREATE TABLE IF NOT EXISTS cache_events(
    cache_id INTEGER, ts TEXT, event TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
CREATE INDEX IF NOT EXISTS idx_access_log_ts ON access_log(ts);
CREATE INDEX IF NOT EXISTS idx_cache_status ON cache(status);
"""


def FTS5_AVAILABLE() -> bool:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


# Columns added to `sessions` after the first release: (name, definition).
_ADDED_COLUMNS = (("agent", "TEXT NOT NULL DEFAULT 'claude-code'"),
                  ("name", "TEXT"))


def _add_column(conn, name: str, definition: str) -> None:
    """Add one column. Two processes may open an old database at once, so the check and
    the ALTER run under the write lock, and a lost race is not an error."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
            if name not in cols:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):
            raise


def _migrate(conn) -> None:
    """Bring a database made by an older version up to date. Only adds; never drops."""
    for name, definition in _ADDED_COLUMNS:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
        if name not in cols:
            _add_column(conn, name, definition)


def connect(readonly: bool = False) -> sqlite3.Connection:
    path = paths.db_path()
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        return conn
    old_umask = os.umask(0o077)  # database and its -wal/-shm sidecars stay owner-only
    try:
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        os.umask(old_umask)
    os.chmod(path, 0o600)
    return conn


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn, key, value):
    with conn:
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
