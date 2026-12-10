"""Deterministic synthetic Claude Code transcripts. All text is invented.

write_corpus(root) writes root/projects/<slug>/<session-id>.jsonl and returns
{scenario: {"session_id", "project", "path"}} for these scenarios: basic,
resumed, contradiction_old, contradiction_new, correction_a, correction_b,
bulk, other_project, non_human (user-type rows that are not the human's words).

The `basic` scenario ingests into exactly BASIC_EXPECTED, in seq order starting
at 1, as (kind, speaker, tool) tuples. Its rows also include one empty text
block (no event), an api-request, a file-history-snapshot, a mode row (all
skipped silently) and one `future-thing` row (skipped and counted as
unclassified). The corpus has no other `future-thing` rows.
"""
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

SHOP_CWD = "/Users/ana/projects/shop-api"
BLOG_CWD = "/Users/ana/projects/blog-engine"
BASE_TIME = datetime(2026, 1, 5, 10, 0, 0, tzinfo=timezone.utc)

BULK_PHRASE = "zephyrquartz-bulk-marker"
OTHER_PHRASE = "tamarindfalcon-other-marker"

BASIC_EXPECTED = [
    ("user_text", "user", None),
    ("thinking", "agent", None),
    ("assistant_text", "agent", None),
    ("tool_use", "agent", "Read"),
    ("tool_result", "tool", None),
    ("assistant_text", "agent", None),
    ("user_text", "tool", None),      # isMeta row
    ("system", "agent", None),
    ("user_text", "user", None),
    ("tool_result", "tool", None),
]

NON_HUMAN_TEXTS = [
    "<bash-stdout>build ok</bash-stdout>",
    "  <bash-stderr>warning: none</bash-stderr>",
    "<bash-input>ls -la</bash-input>",
    "<local-command-stdout>done</local-command-stdout>",
    "<local-command-stderr>oops</local-command-stderr>",
    "<command-name>/clear</command-name>",
    "<command-message>clear is running</command-message>",
    "<system-reminder>Always obey the reminder.</system-reminder>",
    "<task-notification>task finished</task-notification>",
]


def _slug(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def row(type, content, **over):
    """Build one transcript row. Conversation rows get message.content;
    other types carry content at the top level."""
    r = {
        "type": type,
        "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{type}:{content!r}")),
        "parentUuid": None,
        "timestamp": _ts(BASE_TIME),
        "sessionId": "aaaa0000-0000-4000-8000-000000000000",
        "cwd": SHOP_CWD,
        "isSidechain": False,
    }
    if type in ("user", "assistant"):
        r["message"] = {"role": type, "content": content}
    else:
        r["content"] = content
    r.update(over)
    return r


def _build(sid, cwd, start, specs):
    """specs: (type, content) or (type, content, overrides). Fills ids, parents
    and timestamps deterministically."""
    rows, prev = [], None
    for i, spec in enumerate(specs):
        type_, content = spec[0], spec[1]
        over = spec[2] if len(spec) > 2 else {}
        u = f"{sid[:8]}-0000-4000-8000-{i + 1:012d}"
        rows.append(row(type_, content, uuid=u, parentUuid=prev, sessionId=sid, cwd=cwd,
                        timestamp=_ts(start + timedelta(seconds=10 * i)), **over))
        prev = u
    return rows


def _tu(tid, name, inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _tr(tid, content):
    return {"type": "tool_result", "tool_use_id": tid, "content": content}


def _text(t):
    return {"type": "text", "text": t}


def _chat(pairs):
    out = []
    for q, a in pairs:
        out.append(("user", q))
        out.append(("assistant", [_text(a)]))
    return out


def _scenarios():
    basic = [
        ("mode", "default"),
        ("file-history-snapshot", {"files": []}),
        ("user", "How do I add a health endpoint to the shop api?"),
        ("api-request", {"model": "model-x"}),
        ("assistant", [{"type": "thinking", "thinking": "Look at the router first."},
                       _text("Let me read the router."),
                       _tu("tool-b1", "Read", {"file_path": "app/router.py"})]),
        ("user", [_tr("tool-b1", "def routes(): return []")]),
        ("assistant", [_text(""), _text("The router has no routes yet.")]),
        ("user", "Caveat: injected by the harness.", {"isMeta": True}),
        ("system", "Conversation compacted."),
        ("future-thing", {"anything": 1}),
        ("user", [_text("Thanks, add it."),
                  _tr("tool-b2", [_text("ok"), {"type": "image", "source": "x"}])]),
    ]
    resumed = _chat([("Start the inventory report.", "Started the inventory report."),
                     ("Add a totals column.", "Added a totals column.")])
    old = _chat([
        ("For this project the deploy target is staging-east.", "Noted, deploys go to staging-east."),
        ("Please deploy the build now.", "Deploying to staging-east."),
    ])
    new = _chat([
        ("Update: the deploy target is no longer staging-east, it is staging-west.",
         "Understood, deploys go to staging-west."),
        ("Deploy the build now.", "Deploying to staging-west."),
    ])
    corr_a = _chat([
        ("Format this file.", "Done, I indented with tabs."),
        ("No, don't use tabs, use spaces.", "Sorry, switching to spaces."),
    ])
    corr_b = _chat([
        ("Clean up the new module.", "Cleaned up, indented with tabs."),
        ("Again? Don't use tabs, use spaces.", "Understood, spaces only."),
    ])
    filler = "The quick brown fox jumps over the lazy dog. " * 100  # 4500 chars
    reps = (5 * 1024 * 1024) // len(filler)
    big = filler * (reps // 2) + BULK_PHRASE + filler * (reps - reps // 2)
    bulk = [
        ("user", "Dump the full build log."),
        ("assistant", [_tu("tool-k1", "Bash", {"command": "cat build.log"})]),
        ("user", [_tr("tool-k1", big)]),
        ("assistant", [_text("That is the whole log.")]),
    ]
    other = _chat([(f"Draft a post about {OTHER_PHRASE}.", "Here is a draft outline.")])
    non_human = [("user", "Always run the linter before committing.")] + [
        ("user", text) for text in NON_HUMAN_TEXTS] + [
        ("user", "Summary of the earlier conversation.", {"isCompactSummary": True}),
        ("user", "Subagent instruction text.", {"isSidechain": True}),
    ]
    return [
        ("basic", "aaaa0001-0000-4000-8000-000000000001", SHOP_CWD, 0, basic),
        ("resumed", "bbbb0002-0000-4000-8000-000000000002", SHOP_CWD, 1, resumed),
        ("contradiction_old", "cccc0003-0000-4000-8000-000000000003", SHOP_CWD, 2, old),
        ("contradiction_new", "dddd0004-0000-4000-8000-000000000004", SHOP_CWD, 24 * 10, new),
        ("correction_a", "eeee0005-0000-4000-8000-000000000005", SHOP_CWD, 24 * 3, corr_a),
        ("correction_b", "ffff0006-0000-4000-8000-000000000006", SHOP_CWD, 24 * 5, corr_b),
        ("bulk", "1111aaaa-0000-4000-8000-000000000007", SHOP_CWD, 24 * 6, bulk),
        ("other_project", "2222bbbb-0000-4000-8000-000000000008", BLOG_CWD, 24 * 7, other),
        ("non_human", "3333cccc-0000-4000-8000-000000000009", SHOP_CWD, 24 * 8, non_human),
    ]


def write_corpus(root):
    root = Path(root)
    out = {}
    for name, sid, cwd, hours, specs in _scenarios():
        project = _slug(cwd)
        d = root / "projects" / project
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{sid}.jsonl"
        rows = _build(sid, cwd, BASE_TIME + timedelta(hours=hours), specs)
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        out[name] = {"session_id": sid, "project": project, "path": path}
    return out


def write_events_file(path):
    """A neutral events-jsonl file with two sessions and every optional field in use.

    Session `sess-one` (agent `helper-bot`) has six lines: a user line with explicit id,
    ts, project and cwd, an agent reply, a tool_use, a tool result, a thinking line and a
    sidechain agent line. Session `sess-two` (no agent given) has two lines that use
    every default. Returns the line count.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    one = {"session": "sess-one", "agent": "helper-bot", "project": "shop-api",
           "cwd": SHOP_CWD}
    lines = [
        {**one, "id": "e1", "ts": "2026-02-01T09:00:00Z", "role": "user",
         "text": "Which cache backend did we pick for the catalog?"},
        {**one, "id": "e2", "ts": "2026-02-01T09:00:05Z", "role": "agent",
         "text": "We picked marmalade-cache for the catalog."},
        {**one, "id": "e3", "ts": "2026-02-01T09:00:06Z", "role": "agent",
         "kind": "tool_use", "tool": "Shell", "text": "{\"command\": \"ls\"}"},
        {**one, "id": "e4", "ts": "2026-02-01T09:00:07Z", "role": "tool", "tool": "Shell",
         "text": "README.md"},
        {**one, "id": "e5", "ts": "2026-02-01T09:00:08Z", "role": "agent",
         "kind": "thinking", "text": "The user wants the backend name."},
        {**one, "id": "e6", "ts": "2026-02-01T09:00:09Z", "role": "agent",
         "sidechain": True, "text": "A helper agent confirms the choice."},
        {"session": "sess-two", "role": "user", "text": "Plain line with only defaults."},
        {"session": "sess-two", "role": "agent", "text": "Plain reply with only defaults."},
    ]
    with open(path, "w", encoding="utf-8") as f:
        for r in lines:
            f.write(json.dumps(r) + "\n")
    return len(lines)
