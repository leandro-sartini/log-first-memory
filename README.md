# log-first-memory

A Claude Code plugin that keeps every session transcript in a local SQLite database and gives Claude a `recall` command to search it, so it can answer "what did we decide last time?" from the original conversation instead of from a summary.

After you install it, Claude starts each session with a short pinned block of facts and rules. When it needs detail, it runs `recall search` and `recall read` against your full history. You can also run those commands yourself.

## How the memory is layered

```
            pinned at session start
  Agent  <------------------------  L0  hot cache   (hot.md, hard budget)
    |                                 ^  promote / evict / invalidate
    | search, sql ---------------->  L1  index       (FTS5, summaries, access_log,
    | <-------- snippets + pointers   ^               supersessions, proposals)
    | read ----------------------->  L2  event log   (sessions, events; append-only)
    | <-------- verbatim turns        ^
                                   transcripts (*.jsonl written by Claude Code)

  Dreamer (headless, runs in the background): reads access_log + new events,
  writes summaries, cache changes, supersession marks, rule proposals.
```

L2 is the source of truth and is never edited. L1 and L0 are derived from it and can be rebuilt.

## Install

In Claude Code:

```
/plugin marketplace add leandro-sartini/log-first-memory
/plugin install log-first-memory@log-first-memory
```

Then run this inside Claude Code, either by asking Claude to run `recall init` or by typing `! recall init` at the prompt:

```
recall init
```

`recall init` creates the database and ingests every transcript already on disk. It uses no model. Requirements: Python 3.10 or newer with SQLite FTS5 (standard builds have it). There are no other dependencies. `recall doctor` checks the setup.

### Using recall from your own terminal

The plugin's `bin/` folder is on the PATH only inside Claude Code's Bash tool. The command lives at `bin/recall` inside the installed plugin folder. For regular terminal use, clone this repository and add its `bin/` directory to your PATH.

## What happens next

1. Ingest: when a session ends, its transcript is added to the database. Session start also catches up on anything missed.
2. Search: Claude looks things up with `recall search`, `recall sql` and `recall read`. Each lookup is recorded.
3. Pin: a passage that is read repeatedly, from different sessions, becomes a one-line fact in the pinned block, with a pointer to its source.
4. Propose: if you correct Claude the same way more than once, a rule is proposed. It does nothing until you approve it.
5. Measure: `recall stats` shows weekly figures so you can see whether lookups are getting more direct.

## Commands

Pointers look like `s:1a2b3c4d#17`: the first 8 characters of a session id, then an event number.

| Command | What it does |
|---|---|
| `recall search <text>` | Ranked full-text search. Options: `--project P`, `--all-projects`, `--all` (include bulk tool output), `--speaker user\|agent\|tool`, `--since YYYY-MM-DD`, `--limit N` (default 10). |
| `recall read <session> <from>-<to>` | Print a window of events verbatim, for example `recall read 1a2b3c4d 12-24`. At most 60 events per call. |
| `recall sql "<SELECT ...>"` | Run one read-only statement. Output is capped at 200 rows and 20,000 characters. |
| `recall describe` | Show the tables, row counts and the pointer format. |
| `recall render` | Rewrite `hot.md` and print the pinned block. |
| `recall rules` | List rule proposals. Subcommands: `list [--all]`, `approve ID`, `reject ID`, `retire ID`, `edit ID "<text>"`. |
| `recall stats [--weeks N]` | Weekly figures (default 8 weeks). See [docs/how-it-works.md](docs/how-it-works.md). |
| `recall ingest [--path FILE]` | Ingest all transcripts, or one file. |
| `recall dream [--force] [--backfill N]` | Run the dreamer now. `--backfill N` summarises the newest N sessions that have no summary. |
| `recall init`, `recall doctor` | Set up and check the installation. |

`search`, `sql`, `read` and `describe` never change your history. A lookup writes one row to the access log, and a `read` also updates the hit counters of pinned entries it covers.

## How rules are learned, and why they need approval

When you correct Claude in the same way in at least two different sessions, or say once that something holds for all future work, the dreamer proposes a rule: one imperative sentence with pointers to your messages. At the start of your next session, Claude tells you how many proposals are waiting. You review them with `recall rules` and decide with `recall rules approve ID`, `reject ID` or `edit ID "<text>"`. Approved rules appear in the pinned block. Active rules are checked later: if the same correction happens again, the rule is flagged for rewording, and a rule that has not been relevant for 90 active days is suggested for retirement.

Approval is required because the log is not trustworthy as a source of instructions. It contains tool output and web pages, and either could contain text written to steer an agent. So only your own messages count as evidence for a rule, and nothing becomes a standing instruction until you run `recall rules approve`. The approve command refuses to run inside the dreamer, and the skill tells Claude not to approve on its own. A rejected proposal is kept so it is not proposed again.

## Privacy

- The database is a full local copy of your Claude Code transcripts. That includes anything a tool printed, such as file contents, command output and environment variables, which can include secrets. There is no redaction.
- The data directory (default `~/.log-first-memory/`) is mode 700. The database, its write-ahead-log files, `hot.md`, the lock file and the archive files are mode 600, and the archive folders are mode 700. Set `LOG_FIRST_MEMORY_HOME` to put the directory elsewhere.
- The data directory holds a compressed copy of each full transcript (the archive), in addition to the database.
- Nothing leaves your machine except the dreamer's model calls. The dreamer runs `claude -p` using your own Claude Code login and sends session content to the model. This costs model usage. The dreamer runs when at least one session is waiting and either 3 or more are waiting or 24 hours have passed since its last run. It handles up to 20 sessions per run, and after a failed run it waits 24 hours before trying again. To turn it off, set `"dreamer_enabled": false` in `config.json` in the data directory. Ingest, search and the existing cache keep working without it, but no new summaries, facts or rule proposals are made.
- The archive copy exists because Claude Code deletes old transcripts after 30 days. Set `"archive_transcripts": false` to stop making it.
- To delete everything, remove the data directory. Uninstall the plugin to remove the hooks.

## Configuration

Two environment variables change where things live:

| Variable | Meaning | Default |
|---|---|---|
| `LOG_FIRST_MEMORY_HOME` | The data directory. | `~/.log-first-memory` |
| `LOG_FIRST_MEMORY_TRANSCRIPTS` | Where transcripts are read from. It is the directory that holds the per-project folders, and it takes precedence over `CLAUDE_CONFIG_DIR`. | `~/.claude/projects` |

Settings go in `config.json` in the data directory. Any key you leave out keeps its default.

| Key | Default | Meaning |
|---|---|---|
| `bulk_chars` | 4000 | Events longer than this are marked bulk and left out of default search. |
| `promote_reads` | 3 | Reads of the same passage needed to make it a candidate fact. |
| `promote_sessions` | 2 | Different sessions those reads must come from. |
| `promote_window_days` | 30 | Calendar window for counting reads. |
| `evict_active_days` | 45 | A fact with no hit for this many active days is evicted. |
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
| `dreamer_cmd` | `["claude","-p","--model","haiku","--no-session-persistence","--allowedTools","Bash(recall *)"]` | Command that runs the dreamer. The default uses Haiku. A custom command receives the prompt on standard input. |

## Credit

The idea comes from the essay "The bitter lesson for agent memory" by Arjun Kumar (Hatchery, 2 December 2026): https://hatchery.build/blog/the-bitter-lesson-for-agent-memory

From the essay: keeping the raw event log, retrieving from it with SQL and full-text search, and the three-tier hierarchy (hot cache, index, log). The essay proposes that hierarchy and says it did not implement or evaluate it.

Added by this project: a cache sized by recorded use, rule proposals with human approval, and supersession marks that point from an old statement to the newer one that replaced it. These additions have not been benchmarked. This project makes no claim about how well it performs.

## Limitations

- It works with Claude Code only. Ingest sits behind an adapter so other tools could be added later.
- Claude Code's transcript format is undocumented and may change. Ingest skips row types it does not recognise, and `recall doctor` reports how many it skipped. A format change could break ingest until it is updated.
- A `read` is a coarse signal that a result was useful. Someone may open a passage and find it useless, and it still counts. The cache can pin things that were not worth pinning.
- A small model finds the corrections that lead to rule proposals, so some proposals will be wrong. That is what the approval step is for.
- The dreamer costs model usage (see Privacy for when it runs and its caps), and the cache and rule-learning behaviour has not been measured against any benchmark.

## License

MIT. See [LICENSE](LICENSE).
