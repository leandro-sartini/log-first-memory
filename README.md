# log-first-memory

**Memory for coding agents that never throws anything away.**

![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-d97757)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab)
![Dependencies: none](https://img.shields.io/badge/dependencies-none-2ea44f)
![License: MIT](https://img.shields.io/badge/license-MIT-lightgrey)

Every Claude Code session you have ever had is kept, word for word, in a SQLite database on your machine. Claude gets a `recall` command to search it with full-text search and SQL. When you ask "what did we decide last time?", the answer comes from the original conversation, with a pointer to the exact turn.

On top of that log sit two things that are learned from how you work: a small pinned list of facts Claude keeps needing, and behaviour rules proposed from your own corrections, which only take effect when you approve them.

## What it looks like

You, in a new session, weeks later:

```
> In an earlier session I told you which environment is the deploy target
  for the shop api. What is it now?
```

Claude, on its own:

```
$ recall search "deploy target" --all-projects
s:cccc0003#1  2026-01-05  user  For this project the deploy target is staging-east.
s:dddd0004#1  2026-01-15  user  Update: the deploy target is no longer staging-east, it is staging-west.

$ recall read dddd0004 1-5
#1 2026-01-15T10:00:00.000Z user/user_text
Update: the deploy target is no longer staging-east, it is staging-west.
#2 2026-01-15T10:00:10.000Z agent/assistant_text
Understood, deploys go to staging-west.
```

```
The shop api deploy target is now staging-west.

- s:cccc0003#1 (2026-01-05): "For this project the deploy target is staging-east."
- s:dddd0004#1 (2026-01-15): "Update: the deploy target is no longer staging-east,
  it is staging-west."

The January 15 update is the newer statement, so it replaces the January 5 one.
```

This is output from a real Claude Code session running this plugin against the synthetic test sessions in `fixtures/`.

## The idea

Most agent memory tools decide what is worth remembering at the moment you say it. They extract facts or write summaries, and the rest is gone. That forces a guess about which questions you will ask later.

This plugin makes the opposite bet.

| | Write-time memory | log-first-memory |
|---|---|---|
| What is stored | Extracted facts or summaries | Every turn, verbatim |
| When it decides what matters | When you say it | When you ask |
| A detail nobody thought to save | Lost | Still there |
| Can you check a remembered fact | Rarely | Yes, every fact points to its source turn |
| What a better model gives you | The same stored facts | Better searches over the same full log |

The log is the source of truth. Everything else is a cache built from it, and can be deleted and rebuilt.

## How it works

```mermaid
flowchart TB
    T["Claude Code transcripts"]
    L2["L2 Event log<br/>every turn verbatim, append-only"]
    L1["L1 Index<br/>full-text search, session summaries,<br/>lookup history, superseded marks"]
    L0["L0 Hot cache<br/>small pinned file with a hard size limit<br/>rules and facts, each with a source pointer"]
    A(["Claude, in a session"])
    D(["Dreamer<br/>background, small model"])

    T -->|"ingested when a session ends"| L2
    L2 -->|"indexed"| L1
    L1 -->|"facts read again and again"| L0
    L0 -->|"pinned at session start"| A
    A -->|"recall search, recall sql"| L1
    A -->|"recall read"| L2
    D -.->|"summaries, superseded marks, rule proposals"| L1
    D -.->|"promote, evict, replace"| L0
```

- **L2, the event log.** Your transcripts, one row per message, tool call and tool result. It is never edited or summarised.
- **L1, the index.** What makes the log cheap to search: a full-text index, one summary per session, a record of every lookup, and marks that say "this statement was later replaced by that one".
- **L0, the hot cache.** A short block of text Claude sees at the start of every session. It has a fixed size. A fact gets in only after Claude has gone back to read the same passage several times from different sessions. It leaves when it stops being used or a newer statement contradicts it.

The cache is sized by what was actually needed. Nothing is pinned on a guess.

## Quick start

In Claude Code:

```
/plugin marketplace add leandro-sartini/log-first-memory
/plugin install log-first-memory@log-first-memory
```

Then, still inside Claude Code, type:

```
! recall init
```

`recall init` creates the database and loads every transcript already on your disk. It makes no model calls. From then on it works by itself. You can run `recall init` again at any time; it resumes file by file and skips what is already loaded.

Disk use: the database is roughly 1.5 times the size of the text it holds, plus the compressed archive copy of each transcript.

Requirements: Python 3.10 or newer with SQLite FTS5, which standard Python builds include. There is nothing else to install. `recall doctor` checks your setup.

<details>
<summary>Using recall from your own terminal</summary>

The plugin's `bin/` folder is on the PATH only inside Claude Code's Bash tool. The command lives at `bin/recall` inside the installed plugin folder. For regular terminal use, clone this repository and add its `bin/` directory to your PATH.

</details>

## Other agents

Claude Code has the native transcript adapter and the packaged hooks, so the quick start above is the full path for it. Any other agent that can run a shell command can use the memory too:

- Put `bin/` on your PATH, run `recall init`, and paste the output of `recall instructions` into the agent's instruction file. The agent can then search everything already ingested.
- To feed that agent's own sessions in, write them in the neutral `events-jsonl` format into the inbox folder, or call `recall log` from its hooks or wrapper.
- The dreamer can run on any agent that meets a small command contract.

Details and exact commands are in [docs/other-agents.md](docs/other-agents.md).

## What happens while you work

1. **Ingest.** When a session ends, its transcript is added to the log. Session start also catches up on anything missed.
2. **Search.** Claude looks things up with `recall search`, `recall sql` and `recall read`. Each lookup is recorded.
3. **Pin.** A passage read at least 3 times from at least 2 sessions within 30 days becomes a one-line fact in the pinned block, with a pointer to its source.
4. **Propose.** If you correct Claude the same way in two sessions, a rule is proposed. It does nothing until you approve it.
5. **Measure.** `recall stats` shows weekly figures, so you can see whether lookups are getting more direct.

### The dreamer

Steps 3 and 4 need judgment, so a background agent does them while you are away. It reads new sessions and writes through a narrow set of validated commands. In a real run over the synthetic test sessions it produced, among other things:

```
summary     shop-api, 2026-01-15. User said the deploy target is no longer
            staging-east but staging-west, then asked for a deploy. Decided:
            staging-west is the deploy target.

superseded  s:cccc0003#1 -> s:dddd0004#1
            Deploy target changed from staging-east to staging-west by a
            later user message.

pinned      shop-api deploy target is staging-west (set 2026-01-15,
            replacing staging-east). [s:dddd0004#1]

proposed    Indent code with spaces, never tabs.
            evidence: s:eeee0005#3 s:ffff0006#3
```

The dreamer is a small model, and its output varies from run to run. It can only write summaries, propose, and act on candidates that the deterministic code has already selected. It cannot approve a rule.

## Commands

Pointers look like `s:1a2b3c4d#17`: the first 8 characters of a session id, then an event number.

| Command | What it does |
|---|---|
| `recall search <text>` | Ranked full-text search. If no event has every word, it shows partial matches and says so. Options: `--project P`, `--all-projects`, `--all` (include bulk tool output), `--speaker user\|agent\|tool`, `--since YYYY-MM-DD`, `--limit N` (default 10). |
| `recall read <session> <from>-<to>` | Print a window of events verbatim, for example `recall read 1a2b3c4d 12-24`. At most 60 events per call. |
| `recall sql "<SELECT ...>"` | Run one read-only statement. Capped at 200 rows, 20,000 characters and 5 seconds. |
| `recall describe` | Show the tables, row counts and the pointer format. |
| `recall rules` | List rule proposals (inside Claude Code, you decide them with `/log-first-memory:rules`). Subcommands: `list [--all]`, `approve ID`, `reject ID`, `retire ID`, `edit ID "<text>"`. |
| `recall stats [--weeks N]` | Weekly figures (default 8 weeks). See [docs/how-it-works.md](docs/how-it-works.md). |
| `recall render` | Rewrite `hot.md` and print the pinned block. |
| `recall ingest [--format NAME] [--path P]` | Ingest every configured source, or one file or folder. `--format` picks the adapter (`claude-code`, `events-jsonl`); `--path` alone means `claude-code`. |
| `recall log --session ID --role user\|agent\|tool [TEXT]` | Append one event from any agent, without a transcript. Options: `--tool`, `--project`, `--agent`, `--ts`. Text comes from the argument or standard input. Prints the new pointer. |
| `recall instructions [--agent NAME]` | Print a block to paste into any agent's instruction file. |
| `recall dream [--force] [--backfill N]` | Run the dreamer now. `--backfill N` summarises the newest N sessions that have no summary. |
| `recall init`, `recall doctor` | Set up and check the installation. |

`search`, `sql`, `read` and `describe` never change your history. A `search`, `sql` or `read` writes one row to the access log (`describe` writes nothing), and a `read` also updates the hit counters of pinned entries it covers. `read` prints at most 4,000 characters of any one event and says how many it left out; `recall sql` fetches the rest.

SQL is what makes the log more than a pile of text. A few questions it answers that text search cannot:

```sql
-- Everything I said in a project during one week, in order
SELECT e.ts, e.text FROM events e JOIN sessions s ON s.id = e.session_id
WHERE s.project LIKE '%shop-api%' AND e.speaker = 'user'
  AND e.ts BETWEEN '2026-01-05' AND '2026-01-12' ORDER BY e.ts;

-- Which tools ran most often
SELECT tool, count(*) AS n FROM events
WHERE kind = 'tool_use' GROUP BY tool ORDER BY n DESC LIMIT 10;

-- What Claude keeps having to look up
SELECT query, count(*) AS n FROM access_log
WHERE tool = 'search' GROUP BY query ORDER BY n DESC LIMIT 10;
```

## Rules need your approval

When you correct Claude in the same way in at least two different sessions, or say once that something holds for all future work, the dreamer proposes a rule: one imperative sentence with pointers to your messages. At the start of your next session, Claude tells you how many proposals are waiting.

```
> /log-first-memory:rules
Waiting for your decision:
  #2 [proposed] Indent code with spaces, never tabs.  evidence: s:eeee0005#3 s:ffff0006#3

> /log-first-memory:rules approve 2
```

`/log-first-memory:rules` is a command only you can run; Claude cannot invoke it. From your own terminal, `recall rules` and `recall rules approve 2` do the same.

Approved rules appear in the pinned block. They are checked afterwards: if the same correction happens again, the rule is flagged for rewording, and a rule that has not been relevant for 90 active days is suggested for retirement.

Approval is required because a log is not a trustworthy source of instructions. It contains tool output and web pages, and either can contain text written to steer an agent. So:

- Only messages you typed count as evidence for a rule. Tool output, Claude's own statements, compaction summaries, subagent messages and system reminders are refused.
- Rules need your approval. Facts are pinned without approval, are labelled as notes in the pinned block, and are written by a small model from passages that were read repeatedly, so treat them as hints and check the pointer.
- The dreamer is refused on every command that changes a rule. It can only propose.
- A hook blocks Claude's shell tool from running `recall rules approve`, `edit`, `reject` and `retire`, or from editing the database by hand, and the command that approves is one only you can run. This is a guard against an agent being talked into approving a rule, not a sandbox: the agent runs as the same operating system user as you, so a determined workaround is possible. Read proposals before approving them.
- A rejected proposal is kept, so it is not proposed again.

## Privacy

- **The database is a full local copy of your Claude Code transcripts.** That includes anything a tool printed, such as file contents, command output and environment variables, which can include secrets. There is no redaction.
- **Files are owner-only.** The data directory (default `~/.log-first-memory/`) is mode 700. The database, its write-ahead-log files, `hot.md`, the lock file and the archive files are mode 600.
- **There is a second copy.** The data directory also holds a compressed copy of each full transcript, because Claude Code deletes old transcripts after 30 days by default. Set `"archive_transcripts": false` to stop making it.
- **Nothing leaves your machine except the dreamer's model calls.** The dreamer runs `claude -p` with your own Claude Code login and sends session content to the model. This costs model usage. It runs when at least one session is waiting and either 3 or more are waiting or 24 hours have passed since its last run. It handles up to 20 sessions per run, and after a failed run it waits 24 hours before trying again.
- **You can turn the dreamer off.** Set `"dreamer_enabled": false` in `config.json` in the data directory. Ingest, search and the existing cache keep working. No new summaries, facts or rule proposals are made.
- **To delete everything,** remove the data directory. Uninstall the plugin to remove the hooks.

## Configuration

Two environment variables change where things live:

| Variable | Meaning | Default |
|---|---|---|
| `LOG_FIRST_MEMORY_HOME` | The data directory. | `~/.log-first-memory` |
| `LOG_FIRST_MEMORY_TRANSCRIPTS` | Where Claude Code transcripts are read from (it does not affect other `sources`). It is the directory that holds the per-project folders, and it takes precedence over `CLAUDE_CONFIG_DIR`. | `~/.claude/projects` |

<details>
<summary>All settings in <code>config.json</code></summary>

Settings go in `config.json` in the data directory. Any key you leave out keeps its default.

| Key | Default | Meaning |
|---|---|---|
| `bulk_chars` | 4000 | Events longer than this are marked bulk and left out of default search. |
| `promote_reads` | 3 | Reads of the same passage needed to make it a candidate fact. |
| `promote_sessions` | 2 | Different sessions those reads must come from. |
| `promote_window_days` | 30 | Calendar window for counting reads. |
| `evict_active_days` | 45 | A fact with no hit for this many active days is evicted. An active day is a day on which you had at least one session, so time away does not empty the cache. |
| `retire_rule_active_days` | 90 | Active days without relevance before a rule is suggested for retirement. |
| `budget_lines` | 150 | Maximum pinned lines. |
| `budget_rules` | 40 | Maximum active rules within that budget. |
| `render_max_chars` | 9000 | Maximum size of the pinned block. |
| `line_max_chars` | 200 | Maximum length of one pinned line. |
| `sql_max_rows` | 200 | Row cap for `recall sql`. |
| `sql_max_chars` | 20000 | Character cap for `recall sql`. |
| `sql_timeout_seconds` | 5 | Time limit for one `recall sql` statement. |
| `read_max_events` | 60 | Event cap for one `recall read`. |
| `dream_min_sessions` | 3 | New sessions that make the dreamer due. |
| `dream_min_hours` | 24 | Hours since the last run after which the dreamer is due (with at least one session waiting), and the back-off after a failed run. |
| `dream_max_sessions` | 20 | Sessions handled per run. |
| `dreamer_enabled` | true | Set to false to disable the dreamer. |
| `archive_transcripts` | true | Keep a compressed copy of each transcript. |
| `sources` | `[{"format": "claude-code"}]` | What to ingest. Each entry is `{"format": NAME, "path": DIR_OR_FILE}`. `path` is optional for `claude-code` and required otherwise. A directory of `events-jsonl` is scanned recursively for `*.jsonl`. The `inbox/` folder in the data directory is always scanned too. |
| `dreamer_cmd` | `["claude","-p","--model","haiku","--no-session-persistence","--tools","Bash","--allowedTools","Bash(recall *)","--disallowedTools","Agent","mcp__*","--permission-mode","dontAsk","--max-turns","120"]` | Command that runs the dreamer. The default uses Haiku, gives it only the shell tool, allows only `recall` commands and no subagents or MCP tools. A custom `dreamer_cmd` receives the prompt on standard input. |

</details>

## Where the idea comes from

The idea comes from the essay ["The bitter lesson for agent memory"](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory) by Arjun Kumar (Hatchery, 2 December 2026). Read it; it makes the case better than this page does.

**From the essay:** keeping the raw event log, retrieving from it with SQL and full-text search, and the three-tier hierarchy of hot cache, index and log. The essay proposes that hierarchy and says it did not implement or evaluate it.

**Added by this project:** a cache sized by recorded use, rule proposals with human approval, and supersession marks that point from an old statement to the newer one that replaced it.

These additions have not been benchmarked. This project makes no claim about how well it performs. It is an implementation of an idea, with tests for its behaviour and none for its quality as a memory system.

## Limitations

- **Native support is for Claude Code only.** The native transcript adapter and the packaged hooks exist for Claude Code. Other agents use the neutral `events-jsonl` format or `recall log`. These have been tested with synthetic data only, not with specific other products.
- **The transcript format is undocumented** and may change. Ingest skips row types it does not recognise, and `recall doctor` reports how many it skipped. A format change could break ingest until it is updated.
- **A read is a coarse signal of usefulness.** Someone may open a passage and find it useless, and it still counts. The cache can pin things that were not worth pinning.
- **Ranking is simple.** Search favours newer statements and your own words, but a shorter, older statement can still outrank a newer one. The superseded mark, shown under the old result, is the reliable signal.
- **A small model finds the corrections** that lead to rule proposals, so some proposals will be wrong. That is what the approval step is for.
- **The dreamer costs model usage.** See Privacy for when it runs and its caps.
- **macOS and Linux.** The dreamer's lock uses a POSIX call, so Windows is not supported.

## Development

```
git clone https://github.com/leandro-sartini/log-first-memory
cd log-first-memory
python3 -m unittest discover -s tests < /dev/null
```

The tests use only synthetic transcripts generated by `fixtures/generate.py`, and never call a model. The design and the reasoning behind it are in [docs/how-it-works.md](docs/how-it-works.md) and [docs/superpowers/specs](docs/superpowers/specs).

## License

MIT. See [LICENSE](LICENSE).
