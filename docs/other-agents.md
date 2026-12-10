# Using log-first-memory with other agents

Claude Code is the only agent with a native transcript adapter and packaged hooks.
Any other agent that can run a shell command can still use the memory, at one of
three levels. Each level builds on the one before.

No native adapters for other products are included, because their transcript formats
were not available to test against. Other agents go through the neutral format below
or through `recall log`. Contributions are welcome: `src/log_first_memory/ingest/claude_code.py`
is the model, and the adapter interface is described at the top of
`src/log_first_memory/ingest/__init__.py` (`NAME`, `ingest_file(conn, path)`,
`ingest_all(conn, only_changed=False, root=None)`, built on `ingest/common.py`).

## A. Read-only use from any agent

Works immediately for history that is already ingested.

```
git clone https://github.com/leandro-sartini/log-first-memory
export PATH="$PWD/log-first-memory/bin:$PATH"
recall init
recall instructions > snippet.md
```

Paste the text from `recall instructions` into the agent's instruction file (an
`AGENTS.md`, a system prompt or a rules file). It teaches the agent when to look
things up, the four read commands (`search`, `read`, `sql`, `describe`), the pointer
format, and that rule changes are the user's. Add `--agent NAME` to label it.
The agent should run `recall render` at the start of a session to load the pinned notes.

## B. Feeding another agent's sessions in

Pick one of two routes.

**Route 1: write the neutral format into the inbox.** Put `.jsonl` files anywhere
under `<data dir>/inbox/` (default `~/.log-first-memory/inbox/`, created by
`recall init`). The inbox is scanned by `recall ingest`, `recall init` and `recall log`.
It is also scanned at session start, but only when the Claude Code hooks are installed.
With another agent, call `recall ingest` from your own hook or a cron job. To scan other
places, add them to `sources` in `config.json`:

```
{"sources": [{"format": "claude-code"}, {"format": "events-jsonl", "path": "/data/exports"}]}
```

The Claude Code SessionEnd hook ingests the Claude Code transcript of the session that
ended, whatever `sources` says.

Or ingest once: `recall ingest --format events-jsonl --path /data/exports`.

One JSON object per line, UTF-8. A file may hold many sessions.

| Field | Required | Meaning |
|---|---|---|
| `session` | yes | Session id, any non-empty string. It is stored under a short hash prefix plus a cleaned copy of the name (see below). |
| `role` | yes | `user`, `agent` or `tool`. |
| `text` | yes | The content, a non-empty string. |
| `ts` | no | ISO 8601 time. Default: the time of ingest. |
| `id` | no | Stable unique id within the session. Default: a hash of the file path and the byte offset of the line, so re-ingesting is safe. |
| `kind` | no | `user_text`, `assistant_text`, `tool_result`, `tool_use` or `thinking`. Default follows `role`: `user_text`, `assistant_text`, `tool_result`. |
| `tool` | no | Tool name. |
| `project` | no | Default: the name of the file's parent folder. |
| `cwd` | no | Working directory. |
| `agent` | no | Free text naming the agent. Default: `unknown`. Use the same value on every event of a session. |
| `sidechain` | no | `true` for a helper or sub-agent message. |

```
{"session": "run-42", "role": "user", "text": "Use spaces, not tabs.", "ts": "2026-03-04T05:06:07Z", "id": "m1", "project": "shop-api", "cwd": "/home/ana/shop-api", "agent": "my-agent"}
```

Sessions from this format are stored under the id `<8 hex characters>.<name>`. The hex
prefix is a hash of the agent and the session string, and the name is the session string
with every character outside `A-Z a-z 0-9 . _ -` replaced by `_`, cut to 64 characters.
So `session-1` and `session-2` get different pointers, a session string can never match a
Claude Code session id, and the same session string under two agents is two sessions. That
is why `agent` must be the same on every event of one session: a different `agent` value
starts a different session. Pointers use only the short hash prefix, for example
`s:9f3a1c27#3`. The original string is kept in the `name` column of `sessions`, so
`recall sql "SELECT id, name FROM sessions"` finds a session by the name you gave it.

Malformed lines, a partial last line, unknown roles and non-string text are skipped
and counted, never fatal. A file that only grows is resumed from where it stopped.

**Route 2: call `recall log` from the agent's hooks or wrapper**, once per user
message, agent reply and tool result:

```
recall log --session run-42 --role user --agent my-agent "Use spaces, not tabs."
recall log --session run-42 --role agent --agent my-agent "Switching to spaces."
recall log --session run-42 --role tool --tool Shell --agent my-agent < output.txt
```

Text comes from the argument or from standard input. Each call appends one line to
`<data dir>/inbox/<agent>/<session>.jsonl`, ingests it, and prints the pointer of the
new event (for example `s:9f3a1c27#3`). It is refused while `LOG_FIRST_MEMORY_DREAMER=1`.

**Trust note.** An event logged with `--role user` counts as the user's own words, and
only those can serve as evidence for a behaviour rule. Log `--role user` from a wrapper
that sees the real user input, not from a command the model chooses to run. Inside Claude
Code, two guards make it harder for an agent to be talked into forging such events:
`recall log --role user` is refused when `CLAUDECODE=1`, and the PreToolUse hook denies
shell commands that log `--role user` or ingest an `events-jsonl` file. They are guards
against an agent being talked into it, not a barrier, because the agent runs as the same
operating system user and can write the database or the inbox files directly. Outside
Claude Code nothing stops an agent from logging `--role user`. So with other agents, read
rule proposals and their evidence before approving them. Rules still need the user's own
approval in their own terminal.

## C. The dreamer contract

The dreamer is a background agent that writes session summaries, pinned facts and rule
proposals. Search, read and SQL work without it. The default `dreamer_cmd` runs Claude
Code. To use another agent, set `dreamer_cmd` in `config.json` to a command that meets
this contract:

- It receives the prompt on standard input.
- It can run shell commands, with `recall` on its PATH.
- It is launched with `LOG_FIRST_MEMORY_DREAMER=1`. In that mode `recall` allows only
  `search`, `sql`, `read`, `describe`, `dream-write` and `hook` (which does nothing).
  Every other command, including `log` and `ingest`, is refused.
- It should be restricted to running `recall` and nothing else.
- Exit code 0 means it finished.

Generic example, with a placeholder command that you must replace:

```
{"dreamer_cmd": ["my-agent", "--non-interactive", "--allow", "recall *"]}
```

`recall doctor` looks for the executable named first in `dreamer_cmd`. If it is
missing, it prints a warning (not a failure): summaries, pinned facts and rule
proposals need a dreamer command, and search works without it. Set
`"dreamer_enabled": false` to turn the dreamer off.
