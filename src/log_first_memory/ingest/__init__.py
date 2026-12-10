"""Ingest adapters. Each adapter module provides:

    NAME                                   the format name used in config and on the CLI
    ingest_file(conn, path) -> int         new events from one file
    ingest_all(conn, only_changed=False, root=None) -> dict
                                           files, events, unclassified, failed

Add an adapter by writing a module like claude_code.py on top of common.py and listing
it here.
"""
from . import claude_code

ADAPTERS = {m.NAME: m for m in (claude_code,)}


def get(name: str):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise ValueError(f"unknown format {name!r}; known formats: "
                         f"{', '.join(sorted(ADAPTERS))}") from None
