"""Command line entry point: argparse wiring only."""
import argparse
import sqlite3
import sys

from . import cache, db, paths, query, search
from .ingest import claude_code

NOT_INITIALISED = "log-first-memory is not initialised. Run: recall init"


def _cmd_describe(args) -> str:
    return query.describe()


def _add_read(sub):
    sub.add_argument("session", help="session id prefix")
    sub.add_argument("window", help="<from>-<to>")


def _cmd_read(args) -> str:
    seq_from, seq_to = query.parse_range(args.window)
    return query.read_window(args.session, seq_from, seq_to)


def _add_sql(sub):
    sub.add_argument("statement")


def _cmd_sql(args) -> str:
    result = query.run_sql(args.statement)
    if result.startswith(query.ERROR_PREFIX):
        raise ValueError(result[len(query.ERROR_PREFIX):])
    return result


def _add_ingest(sub):
    sub.add_argument("--path", help="ingest one transcript file instead of all")


def _cmd_ingest(args) -> str:
    conn = db.connect()
    try:
        if args.path:
            return f"ingested {claude_code.ingest_file(conn, args.path)} events"
        r = claude_code.ingest_all(conn)
        return (f"ingested {r['events']} events from {r['files']} files "
                f"({r['unclassified']} unclassified rows)")
    finally:
        conn.close()


def _add_search(sub):
    sub.add_argument("text")
    scope = sub.add_mutually_exclusive_group()
    scope.add_argument("--project")
    scope.add_argument("--all-projects", action="store_true")
    sub.add_argument("--all", action="store_true", help="include bulk tool output")
    sub.add_argument("--speaker", choices=["user", "agent", "tool"])
    sub.add_argument("--since", metavar="YYYY-MM-DD")
    sub.add_argument("--limit", type=int, default=10)


def _cmd_search(args) -> str:
    hits, notice = search.search_with_notice(
        args.text, args.project, args.all_projects, args.all, args.speaker,
        args.since, args.limit)
    return search.format_hits(hits, notice)


def _cmd_render(args) -> str:
    conn = db.connect()
    try:
        cache.write_hot(conn)
        return cache.render(conn)
    finally:
        conn.close()


# name -> (help, argument setup or None, handler). Later tasks add rows here.
COMMANDS = {
    "describe": ("show tables, counts and the pointer format", None, _cmd_describe),
    "read": ("print a window of events verbatim", _add_read, _cmd_read),
    "sql": ("run one read-only SELECT", _add_sql, _cmd_sql),
    "search": ("ranked full-text search", _add_search, _cmd_search),
    "render": ("write hot.md and print the pinned cache", None, _cmd_render),
    "ingest": ("ingest transcripts into the log", _add_ingest, _cmd_ingest),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="recall")
    subs = parser.add_subparsers(dest="command", required=True)
    for name, (help_, setup, _) in COMMANDS.items():
        sub = subs.add_parser(name, help=help_)
        if setup:
            setup(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler = COMMANDS[args.command][2]
    try:
        out = handler(args)
    except sqlite3.OperationalError as e:
        if not paths.db_path().exists():
            print(NOT_INITIALISED, file=sys.stderr)
        else:
            print(f"error: {e}", file=sys.stderr)
        return 2
    except (LookupError, ValueError, OSError) as e:
        print(str(e).replace("\n", " "), file=sys.stderr)
        return 2
    print(out)
    return 0
