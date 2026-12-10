"""Command line entry point: argparse wiring only."""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import (cache, db, doctor, dream, dreamwrite, hooks, ingest, logevent, paths, query,
               rules, search, stats)

INSTRUCTIONS = Path(__file__).with_name("agent_instructions.md")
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
    sub.add_argument("--path", help="ingest this file or folder instead of the "
                                    "configured sources")
    sub.add_argument("--format", help="adapter to use: "
                                      + ", ".join(sorted(ingest.ADAPTERS))
                                      + " (default with --path: claude-code)")


def _summary(r) -> str:
    failed = f", {r['failed']} files failed and will be retried" if r["failed"] else ""
    return (f"ingested {r['events']} events from {r['files']} files "
            f"({r['unclassified']} unclassified rows{failed})")


def _cmd_ingest(args) -> str:
    fmt = args.format or ("claude-code" if args.path else None)
    adapter = ingest.get(fmt) if fmt else None
    conn = db.connect()
    try:
        if args.path:
            path = Path(args.path).expanduser()
            if not path.exists():
                raise ValueError(f"no such path: {args.path}")
            if path.is_file():
                return f"ingested {adapter.ingest_file(conn, path)} events"
            return _summary(adapter.ingest_all(conn, root=path))
        return _summary(ingest.ingest_all_sources(conn, format=fmt))
    finally:
        conn.close()


def _add_log(sub):
    sub.add_argument("--session", required=True, help="session id (any string)")
    sub.add_argument("--role", required=True, choices=["user", "agent", "tool"])
    sub.add_argument("--tool", help="tool name, for tool rows")
    sub.add_argument("--project")
    sub.add_argument("--agent", default="unknown", help="name of the agent writing this")
    sub.add_argument("--ts", metavar="ISO", help="ISO 8601 time (default: now)")
    sub.add_argument("text", nargs="?", help="the text; read from standard input if absent")


def _cmd_log(args) -> str:
    if os.environ.get("LOG_FIRST_MEMORY_DREAMER") == "1":
        raise ValueError("the dreamer may not run recall log")
    if args.role == "user" and os.environ.get("CLAUDECODE") == "1":
        raise ValueError("recall log --role user is refused inside Claude Code: its "
                         "sessions are ingested from transcripts, not through recall log")
    text = args.text if args.text is not None else sys.stdin.read().rstrip("\n")
    conn = db.connect()
    try:
        return logevent.log_event(conn, args.session, args.role, text, args.agent,
                                  args.tool, args.project, args.ts)
    finally:
        conn.close()


def _add_instructions(sub):
    sub.add_argument("--agent", help="name of the agent the block is for")


def _cmd_instructions(args) -> str:
    text = INSTRUCTIONS.read_text(encoding="utf-8").rstrip("\n")
    if args.agent:
        name = " ".join(args.agent.split())[:80]
        text = f"(For the agent named {name}.)\n\n" + text
    return text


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


def _add_rules(sub):
    acts = sub.add_subparsers(dest="action")
    lst = acts.add_parser("list", help="show rules grouped by what needs attention")
    lst.add_argument("--all", action="store_true", help="include retired and rejected")
    for name in ("approve", "reject", "retire"):
        acts.add_parser(name).add_argument("id", type=int)
    edit = acts.add_parser("edit")
    edit.add_argument("id", type=int)
    edit.add_argument("text")


def _cmd_rules(args) -> str:
    conn = db.connect()
    try:
        action = args.action or "list"
        if action == "list":
            return rules.format_listing(conn, getattr(args, "all", False))
        if action == "edit":
            rules.edit(conn, args.id, args.text)
        else:
            getattr(rules, action)(conn, args.id)
        return f"rule {args.id}: {action} done"
    finally:
        conn.close()


def _add_dream_write(sub):
    acts = sub.add_subparsers(dest="dw_action", required=True)
    s = acts.add_parser("summary")
    s.add_argument("session")
    s.add_argument("text")
    f = acts.add_parser("fact")
    f.add_argument("text")
    f.add_argument("--ref", action="append", default=[], dest="refs")
    f.add_argument("--scope", default="global")
    sp = acts.add_parser("supersede")
    for a in ("old_ref", "new_ref", "note"):
        sp.add_argument(a)
    p = acts.add_parser("propose-rule")
    p.add_argument("ref")
    p.add_argument("--text")
    p.add_argument("--matches", type=int)
    p.add_argument("--standing", action="store_true")
    p.add_argument("--scope", default="global")
    t = acts.add_parser("touch")
    t.add_argument("cache_id", type=int)
    t.add_argument("session")
    acts.add_parser("retire-suggest").add_argument("rule_id", type=int)


def _cmd_dream_write(args) -> str:
    if os.environ.get("LOG_FIRST_MEMORY_DREAMER") != "1":
        raise ValueError("dream-write is only available to the dreamer")
    a = args.dw_action
    if a == "summary":
        return dreamwrite.summary(args.session, args.text)
    if a == "fact":
        return dreamwrite.fact(args.text, args.refs, args.scope)
    if a == "supersede":
        return dreamwrite.supersede(args.old_ref, args.new_ref, args.note)
    if a == "propose-rule":
        return dreamwrite.propose_rule(args.ref, args.text, args.matches, args.standing,
                                       args.scope)
    if a == "touch":
        return dreamwrite.touch(args.cache_id, args.session)
    return dreamwrite.retire_suggest(args.rule_id)


def _add_dream(sub):
    sub.add_argument("--force", action="store_true", help="run even if not due")
    sub.add_argument("--backfill", type=int, default=0, metavar="N",
                     help="summarise the newest N sessions that lack a summary")


def _cmd_dream(args) -> str:
    code = dream.run(args.force, args.backfill)
    return {0: "dream complete", 1: "dream skipped", 2: "dream failed"}[code]


def _add_stats(sub):
    sub.add_argument("--weeks", type=int, default=8)


def _cmd_stats(args) -> str:
    conn = db.connect(readonly=True)
    try:
        return stats.format_table(stats.weekly(conn, args.weeks))
    finally:
        conn.close()


def _add_hook(sub):
    sub.add_argument("event", choices=["session-start", "session-end"])


def _cmd_hook(args) -> None:
    """Never fails and never prints anything but the hook's intended text."""
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            return
        if args.event == "session-start":
            text = hooks.session_start(payload)
            if text:
                sys.stdout.write(text + "\n")
        else:
            hooks.session_end(payload)
    except Exception:
        return


def _exit_with(code: int) -> None:
    if code:
        raise SystemExit(code)


def _cmd_init(args) -> None:
    _exit_with(doctor.init())


def _cmd_doctor(args) -> None:
    _exit_with(doctor.report())


# name -> (help, argument setup or None, handler). Later tasks add rows here.
COMMANDS = {
    "describe": ("show tables, counts and the pointer format", None, _cmd_describe),
    "read": ("print a window of events verbatim", _add_read, _cmd_read),
    "sql": ("run one read-only SELECT", _add_sql, _cmd_sql),
    "search": ("ranked full-text search", _add_search, _cmd_search),
    "render": ("write hot.md and print the pinned cache", None, _cmd_render),
    "rules": ("review behaviour-rule proposals", _add_rules, _cmd_rules),
    "dream-write": ("validated writes for the dreamer", _add_dream_write, _cmd_dream_write),
    "dream": ("run the background dreamer", _add_dream, _cmd_dream),
    "stats": ("weekly figures showing whether the system is improving", _add_stats,
              _cmd_stats),
    "hook": ("Claude Code hook entry point (reads JSON on stdin)", _add_hook, _cmd_hook),
    "init": ("create the database and ingest existing transcripts", None, _cmd_init),
    "doctor": ("check the installation", None, _cmd_doctor),
    "log": ("append one event from any agent to the log", _add_log, _cmd_log),
    "instructions": ("print a block to paste into any agent's instruction file",
                     _add_instructions, _cmd_instructions),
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


# The dreamer is an agent running in a shell: it gets the lookups and its own write command.
DREAMER_COMMANDS = ("search", "sql", "read", "describe", "dream-write", "hook")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if os.environ.get("LOG_FIRST_MEMORY_DREAMER") == "1" and args.command not in DREAMER_COMMANDS:
        print(f"the dreamer may not run recall {args.command}", file=sys.stderr)
        return 2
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
    if out is not None:
        print(out)
    return 0
