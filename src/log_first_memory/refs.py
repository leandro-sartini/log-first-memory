"""Pointers of the form s:<first 8 chars of session id>#<seq>."""
import re

_REF = re.compile(r"^s:([0-9A-Za-z._-]+)#(\d+)$")


def format_ref(session_id: str, seq: int) -> str:
    return f"s:{session_id[:8]}#{seq}"


def parse_ref(ref: str) -> tuple[str, int]:
    m = _REF.match(ref.strip()) if isinstance(ref, str) else None
    if not m:
        raise ValueError(f"bad reference {ref!r}, expected s:<session prefix>#<seq>")
    return m.group(1), int(m.group(2))


def resolve_session(conn, prefix: str) -> str:
    prefix = prefix.strip()
    if prefix.startswith("s:"):
        prefix = prefix[2:]
    rows = conn.execute("SELECT id FROM sessions WHERE substr(id, 1, ?) = ?",
                        (len(prefix), prefix)).fetchall()
    if not rows:
        raise LookupError(f"no session matches {prefix!r}")
    if len(rows) > 1:
        raise LookupError(f"ambiguous: {len(rows)} sessions match {prefix!r}")
    return rows[0][0]
