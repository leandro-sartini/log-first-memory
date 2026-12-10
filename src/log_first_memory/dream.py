"""The dreamer runner: decides when to run, launches the headless agent, tracks progress."""
import fcntl
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import cache, config, db, paths, refs

TEMPLATE = Path(__file__).with_name("dreamer_prompt.md")
BIN_DIR = Path(__file__).resolve().parents[2] / "bin"
TIMEOUT_SECONDS = 900
OK, SKIPPED, FAILED = 0, 1, 2
CLAUDE_SESSION_VARS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION")


def pending_sessions(conn, limit: int) -> list[str]:
    """Non-dreamer sessions that ended after the marker, oldest first."""
    marker = db.get_meta(conn, "dreamed_through") or ""
    rows = conn.execute(
        "SELECT id FROM sessions WHERE COALESCE(is_dreamer, 0)=0 AND ended_at > ? "
        "ORDER BY ended_at, id LIMIT ?", (marker, limit)).fetchall()
    return [r[0] for r in rows]


def backfill_sessions(conn, count: int) -> list[str]:
    """The newest `count` non-dreamer sessions that have no summary."""
    rows = conn.execute(
        "SELECT id FROM sessions WHERE COALESCE(is_dreamer, 0)=0 AND id NOT IN "
        "(SELECT session_id FROM summaries) ORDER BY ended_at DESC, id DESC LIMIT ?",
        (count,)).fetchall()
    return [r[0] for r in rows]


def is_due(conn, now: datetime) -> bool:
    cfg = config.load()
    if not cfg["dreamer_enabled"]:
        return False
    pending = pending_sessions(conn, cfg["dream_max_sessions"])
    if not pending:
        return False
    last = db.get_meta(conn, "last_dream_at")
    failed = db.get_meta(conn, "last_dream_status", "ok") != "ok"
    if len(pending) >= cfg["dream_min_sessions"] and not failed:
        return True
    if not last:
        return True
    try:
        last_dt = datetime.strptime(last, cache._TS_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return (now - last_dt).total_seconds() / 3600 >= cfg["dream_min_hours"]


def _session_lines(conn, sessions: list[str]) -> str:
    lines = []
    for sid in sessions:
        n = conn.execute("SELECT count(*) FROM events WHERE session_id=?", (sid,)).fetchone()[0]
        lines.append(f"session s:{sid[:8]} | {n} events")
    return "\n".join(lines) or "(none)"


def _candidate_lines(conn, now: datetime) -> str:
    lines = [f"{refs.format_ref(c.session_id, c.seq_from)}-{c.seq_to} "
             f"(read {c.reads} times in {c.sessions} sessions, project {c.project or '-'})"
             for c in cache.candidates(conn, now)]
    return "\n".join(lines) or "(none)"


def _rule_lines(conn) -> str:
    limit = config.load()["retire_rule_active_days"]
    lines = []
    for r in conn.execute("SELECT * FROM cache WHERE kind='rule' ORDER BY id"):
        unused = (r["status"] == "active"
                  and cache.active_days_since(conn, r["last_hit_at"] or "") >= limit)
        lines.append(f"{r['id']} | {r['status']} | {r['text']}" + (" | unused" if unused else ""))
    return "\n".join(lines) or "(none)"


def _fact_lines(conn) -> str:
    lines = [f"{r['id']} | {r['text']} | {', '.join(cache._source_refs(r['source_refs']))}"
             for r in conn.execute("SELECT * FROM cache WHERE kind='fact' "
                                   "AND status='active' ORDER BY id")]
    return "\n".join(lines) or "(none)"


def build_prompt(conn, sessions: list[str], now: datetime | None = None) -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    fills = {"{{sessions}}": _session_lines(conn, sessions),
             "{{candidates}}": _candidate_lines(conn, cache._now(now)),
             "{{rules}}": _rule_lines(conn),
             "{{facts}}": _fact_lines(conn)}
    for key, value in fills.items():
        text = text.replace(key, value)
    return text


def _run_dreamer(conn, prompt: str) -> tuple[bool, str]:
    cfg = config.load()
    cwd = paths.dreamer_cwd()
    cwd.mkdir(parents=True, exist_ok=True)
    # Only the child's environment carries the guard; this process never sets it.
    env = dict(os.environ)
    for name in CLAUDE_SESSION_VARS:
        env.pop(name, None)
    env["LOG_FIRST_MEMORY_DREAMER"] = "1"
    env["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")
    try:
        done = subprocess.run(cfg["dreamer_cmd"], input=prompt.encode("utf-8"), cwd=cwd,
                              env=env, timeout=TIMEOUT_SECONDS, capture_output=True)
    except FileNotFoundError:
        return False, "dreamer command not found"
    except subprocess.TimeoutExpired:
        return False, "dreamer timed out"
    except OSError as exc:
        return False, f"dreamer could not start: {exc}"
    if done.returncode == 0:
        return True, "ok"
    err = done.stderr.decode("utf-8", errors="replace")[-500:]
    return False, err or f"dreamer exited with code {done.returncode}"


def run(force: bool = False, backfill: int = 0, now: datetime | None = None) -> int:
    """0 ok, 1 skipped (not due or already running), 2 failed."""
    now = cache._now(now)
    conn = db.connect()
    try:
        if not force and not backfill and not is_due(conn, now):
            return SKIPPED
        lock_path = paths.home() / "dream.lock"
        os.close(os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600))
        os.chmod(lock_path, 0o600)
        with open(lock_path, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return SKIPPED
            cache.evict_stale(conn, now)
            cfg = config.load()
            if backfill:
                sessions = backfill_sessions(conn, backfill)
            else:
                sessions = pending_sessions(conn, cfg["dream_max_sessions"])
            if not sessions:
                return SKIPPED
            ok, status = _run_dreamer(conn, build_prompt(conn, sessions, now))
            db.set_meta(conn, "last_dream_at", cache._iso(now))
            db.set_meta(conn, "last_dream_status", status)
            if ok and sessions and not backfill:
                newest = conn.execute(
                    f"SELECT max(ended_at) FROM sessions WHERE id IN "
                    f"({','.join('?' * len(sessions))})", sessions).fetchone()[0]
                db.set_meta(conn, "dreamed_through", newest)
            return OK if ok else FAILED
    finally:
        conn.close()


def spawn_detached() -> None:
    subprocess.Popen([sys.executable, str(BIN_DIR / "recall"), "dream"],
                     start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
