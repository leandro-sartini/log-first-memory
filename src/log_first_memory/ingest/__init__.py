"""Ingest adapters. Each adapter module provides:

    NAME                                   the format name used in config and on the CLI
    ingest_file(conn, path) -> int         new events from one file
    ingest_all(conn, only_changed=False, root=None) -> dict
                                           files, events, unclassified, failed

Add an adapter by writing a module like claude_code.py on top of common.py and listing
it here.
"""
from pathlib import Path

from .. import config, paths
from . import claude_code, events_jsonl

ADAPTERS = {m.NAME: m for m in (claude_code, events_jsonl)}


def get(name: str):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise ValueError(f"unknown format {name!r}; known formats: "
                         f"{', '.join(sorted(ADAPTERS))}") from None


def configured_sources(cfg: dict | None = None) -> list[tuple[str, str | None]]:
    """(format, path) for every source to ingest: the config's `sources`, plus the inbox
    folder when it exists. Entries that are not objects with a string format are dropped."""
    cfg = cfg or config.load()
    out = []
    for entry in cfg["sources"]:
        if isinstance(entry, dict) and isinstance(entry.get("format"), str):
            path = entry.get("path")
            out.append((entry["format"], path if isinstance(path, str) and path else None))
    inbox = paths.home() / "inbox"
    if inbox.is_dir() and not any(
            fmt == events_jsonl.NAME and path and Path(path).expanduser() == inbox
            for fmt, path in out):
        out.append((events_jsonl.NAME, str(inbox)))
    return out


def _root(fmt: str, path: str | None):
    if fmt == claude_code.NAME:
        if paths.transcripts_override():
            return paths.transcripts_root()
        return Path(path).expanduser() if path else None
    if path is None:
        raise ValueError(f"source {fmt!r} needs a path")
    return Path(path).expanduser()


def ingest_all_sources(conn, only_changed: bool = False, progress=None,
                       format: str | None = None) -> dict:
    """Ingest every configured source (or only those of one format). A source that
    fails is counted in `failed`; the others still run."""
    total = {"files": 0, "events": 0, "unclassified": 0, "failed": 0}
    for fmt, path in configured_sources():
        if format is not None and fmt != format:
            continue
        try:
            result = get(fmt).ingest_all(conn, only_changed=only_changed,
                                         root=_root(fmt, path), progress=progress)
        except Exception:
            total["failed"] += 1
            continue
        for key in total:
            total[key] += result[key]
    return total
