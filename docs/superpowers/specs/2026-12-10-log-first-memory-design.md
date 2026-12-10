# log-first-memory: design

Date: 2026-12-10
Status: draft, awaiting approval

## Intent

Give a coding agent a memory that never throws anything away. Every session is kept verbatim in a local SQLite database the agent can query with SQL and full-text search. Everything else (a small pinned file, session summaries, learned rules) is a cache derived from that log and sized by what the agent has actually needed.

**Why.** The essay "The bitter lesson for agent memory" (Arjun Kumar, Hatchery, 2026-12-02, https://hatchery.build/blog/the-bitter-lesson-for-agent-memory) reports that letting an agent query its own raw event log matches or beats specialised memory systems on the major benchmarks at a fraction of the cost, and that the advantage grows with model strength. Its argument: systems that extract facts or summaries at write time must guess future questions and lose information; search over the raw log defers compression until the question is known. The essay proposes a three-tier hierarchy of derived views over an immutable log (hot cache, index, log) and explicitly does not build or evaluate it. This project builds it, and adds the part the essay leaves open: the cache is sized by measured use, and the system learns behaviour rules with human approval.

**Who it is for.** People who use Claude Code daily and have months of session transcripts sitting unused. It is a public repo on the owner's personal GitHub (`leandro-sartini/log-first-memory`), so a stranger must be able to install it with one command and understand it from the README.

## Goals

1. Ingest Claude Code session transcripts into one local SQLite database, verbatim and append-only.
2. Give the agent four read-only tools over it: `search`, `sql`, `read`, `describe`.
3. Maintain a small hot cache, pinned into context at session start, whose contents are chosen by recorded use and never by a write-time guess.
4. Every cached fact cites the events that prove it and is removed or replaced when unused or contradicted.
5. Learn behaviour: detect repeated user corrections, propose a rule with evidence, apply it only after the user approves, then check whether it worked.
6. Stay useful as the log grows: supersession marks, recency and project-aware ranking, speaker-aware ranking, bulk output kept out of default search.
7. Make improvement measurable with a `stats` command.
8. Zero runtime dependencies beyond Python 3.10+ standard library (which includes SQLite with FTS5 on standard builds).

## Non-goals (v1)

- Other harnesses (Codex, Cursor, and so on). Ingest is isolated behind an adapter interface so they can be added later.
- Vector embeddings, knowledge graphs, any hosted service, any sync between machines.
- A UI. The interface is the CLI and the pinned file.
- Running the public memory benchmarks (LongMemEval, BEAM, DolphinBench). Worth doing later; not required to ship.
- Secret redaction. The database is a local copy of transcripts the user already has on disk. The README says so plainly.
- Migrating or replacing any existing hand-written memory files a user already has.

## Anti-goals

- **Rewriting the log.** Nothing ever edits or summarises L2 in place. If L0 and L1 are deleted, they can be rebuilt from L2.
- **Unreviewed self-instruction.** The agent must never gain a new behaviour rule without the user approving it. The log contains tool output and web content; evidence for a rule comes only from user-authored messages.
- **A pinned file that grows.** The hot cache has a hard line budget. If it can overflow, the design has failed.
- **Shipping private data.** The repo contains code and synthetic fixtures only. No real transcripts, no employer data, in code, tests, docs or git history.

## Constraints

- Python standard library only at runtime. Tests use `unittest`.
- Packaged as a Claude Code plugin (skill + hooks) wrapping a CLI named `recall`.
- All data lives in one directory, default `~/.log-first-memory/` (override with `LOG_FIRST_MEMORY_HOME`), created with mode 700; the database file is mode 600.
- All agent-facing tools open the database read-only. Only `ingest` and `dream` write.
- Built and tested against synthetic transcripts generated in the repo.
- License: MIT. (Builder's call unless the owner says otherwise.)

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | **CLI + skill + hooks, packaged as a plugin** (chosen) | Fewest moving parts. Works in headless runs. Agent calls it through its shell tool. Any harness with a shell can use it later. |
| B | MCP server exposing the four tools | Nicer tool schemas, but a long-running process to install and debug, and headless `claude -p` runs do not see MCP tools, which breaks the dreamer. |
| C | No database: a skill that greps the JSONL transcripts | Simplest, but no SQL, no ranking, no access log, so no measured cache and no learning. It is the essay's baseline minus its retrieval mechanism. |

A was proposed by the designer and accepted by the owner in conversation. The self-sizing cache, the rule-proposal loop, the measures against log growth, the name, and public release on personal GitHub were decided by the owner. The remaining specifics below are the designer's calls unless marked **(owner)**.

## Architecture

```
            pinned at session start
  Agent  <──────────────────────────  L0  hot cache   (hot.md, hard budget)
    │                                   ▲  promote / evict / invalidate
    │ search, sql ──────────────────►  L1  index       (FTS5, summaries, access_log,
    │ ◄──────── snippets + pointers     ▲               supersessions, proposals)
    │ read ─────────────────────────►  L2  event log   (sessions, events; append-only)
    │ ◄──────── verbatim turns          ▲  ingest at session end
                                     transcripts (*.jsonl written by the harness)

  Dreamer (headless, idle time): reads access_log + new events,
  writes summaries, cache changes, supersession marks, rule proposals.
```

### L2: event log

Source: `~/.claude/projects/<project-slug>/<session-id>.jsonl`. Each line is a JSON object with a `type`. Observed on a real file (field names only): conversation rows have `type` in `user`, `assistant`, `system`, with `message.content` either a string or a list of blocks of type `text`, `thinking`, `tool_use`, `tool_result`; plus `uuid`, `parentUuid`, `timestamp`, `sessionId`, `cwd`, `gitBranch`, `isSidechain`, `isMeta`. Many other row types exist (`api-request`, `api-request-blob`, `file-history-snapshot`, `mode`, `queue-operation`, and more); these are harness bookkeeping and duplicate the conversation.

Ingest rules:
- Keep `user`, `assistant`, `system` rows. Skip every other type. The builder must treat unknown types as skippable, since this format is undocumented and changes between versions.
- One `events` row per content block, so a single assistant message with text and two tool calls becomes three events. `seq` is a per-session integer in file order.
- `kind` is one of `user_text`, `assistant_text`, `thinking`, `tool_use`, `tool_result`, `system`. `speaker` is `user`, `agent` or `tool`. A `user` row whose content is a `tool_result` has speaker `tool`, not `user`. This distinction is load-bearing for rule learning.
- Text is stored verbatim and in full. `bulk` is set to 1 for `tool_result` and `thinking` events and for any event over a size threshold (default 4,000 characters).
- Ingest is incremental and idempotent: it tracks a byte offset per file and uses the row `uuid` as a uniqueness key, so re-running is safe and a session that is resumed later gets its new rows appended.
- Sidechain (subagent) rows are kept and flagged.
- Sessions created by the dreamer itself are never ingested (see Dreamer).

Tables (names are fixed; the builder may add columns and indexes):

```
sessions(id PK, project, cwd, started_at, ended_at, event_count, source_path, is_dreamer)
events(id PK, session_id, seq, ts, uuid UNIQUE, kind, speaker, tool, text, bulk, sidechain)
ingest_state(source_path PK, byte_offset, mtime)
```

### L1: index

```
events_fts            FTS5 over events.text, external-content, non-bulk events only
events_fts_all        FTS5 over all events (used only with search --all)
summaries(session_id PK, summary, created_at)
access_log(id PK, ts, session_id_caller, tool, query, hit_session_id, seq_from, seq_to, used)
supersessions(old_session_id, old_seq, new_session_id, new_seq, note, created_at)
```

- `access_log` gets one row per `search`, `sql` and `read` call. `session_id_caller` is the session doing the lookup (from the environment the harness provides to the shell; empty if unknown).
- `used = 1` is recorded for `read` calls. A `read` is the signal that a search result was worth opening. For `search` and `sql` rows the hit columns are NULL and `used = 0`; their output is not parsed.
- **Caller session id.** Claude Code sets `CLAUDE_CODE_SESSION_ID` in every Bash tool and hook subprocess (documented in its env-vars reference, checked 2026-12-10), so `recall` reads it directly. If it is absent (the CLI was run by hand outside a session) the row is logged with an empty caller and **does not count** toward the "different caller sessions" requirement, so an unknown caller can delay a promotion but never cause one. Lookups made by the dreamer are not logged at all.
- Promotion counts are keyed by the **turns read** (`hit_session_id`, overlapping `seq` range), not by the query string, so different searches that land on the same turns count together.

### L0: hot cache

```
cache(id PK, kind, scope, text, source_refs, hits, last_hit_at, status, created_at)
```

- `kind` is `fact` or `rule`. `scope` is `global` or a project slug. `status` is `active`, `evicted`, `replaced`, `candidate`, `proposed`, `needs-rewording`, `rejected`, `retired`. A `needs-rewording` rule stays pinned until the user edits or retires it.
- `source_refs` is a list of pointers in the form `s:<session-id-prefix>#<seq>`. A row with no source refs cannot be `active`.
- `recall render` writes `hot.md` from active rows: rules first, then facts, each line ending with its pointer. The SessionStart hook prints the global entries plus the current project's entries.
- **Budget:** 150 lines total, of which at most 40 are rules. Adding a fact when full evicts the fact with the oldest `last_hit_at`. Rules are never auto-evicted.
- **Promotion (facts):** turns read at least 3 times, from at least 2 different caller sessions, within 30 days, become candidates. The dreamer writes the one-line fact text from those turns. Deterministic code decides *whether* to promote; the model only writes the sentence.
- **Hits on pinned entries.** A pinned fact is already in context, so the agent rarely re-reads its source. An active entry therefore gets a hit in two ways: (a) a `read` whose range overlaps one of its `source_refs`, and (b) the dreamer, while summarising a session, records which active facts and rules were relevant in it (`recall dream-write touch ID --session S`). Both update `hits` and `last_hit_at`.
- **Eviction:** a fact with no hit in 45 **active days** is evicted. An active day is a calendar day with at least one ingested non-dreamer session, so a holiday does not empty the cache. Rule retirement (90) uses active days too. The 30-day promotion window is plain calendar time. Evicted facts remain in the log and can be promoted again.
- **Invalidation:** when the dreamer records a supersession that touches a fact's source turns, the fact is marked `replaced` and a new fact citing the newer turns takes its place.
- All thresholds live in one config file (`config.json` in the data directory) with these defaults.

### CLI

```
recall search <text> [--project P | --all-projects] [--all] [--speaker user|agent|tool]
                     [--since DATE] [--limit N]
recall sql "<SELECT ...>"
recall read <session> <from>-<to>
recall describe
recall ingest [--path FILE]
recall dream [--force]
recall render
recall rules [list | approve ID | reject ID | edit ID "<text>"]
recall stats
recall init | doctor
```

- `search` returns ranked snippets, each with session id, seq, date, speaker, and a `superseded by s:…#…` marker when applicable. Default scope is the current project, non-bulk events. Ranking is FTS5 bm25 adjusted by recency (newer first on near ties) and speaker (user statements above agent claims above tool output). Exact weighting is the builder's call; it must be a single documented function with a test.
- `sql` accepts a single read-only statement. Enforced by opening the connection read-only (`mode=ro`) plus an authorizer that denies everything except reads, not by string matching. Output is capped (default 200 rows, 20,000 characters) with a truncation notice.
- `read` prints the verbatim window, capped at 60 events per call.
- `describe` prints the schema, row counts, date range, and one sample row per table, so the agent can write SQL without guessing.
- `doctor` checks Python version, FTS5 availability, data directory permissions, transcript directory, and hook installation.

### Plugin packaging

- `skills/log-first-memory/SKILL.md`: teaches the agent when to look things up (before asking the user something they may have said before, when a pinned fact needs detail, when the user says "like last time"), how to go search → read, and to trust a pinned line's pointer over its own recollection.
- Hooks: `SessionStart` prints the hot cache and any pending rule proposals (count plus the one-line instruction to run `recall rules`). `SessionEnd` runs `recall ingest` for that transcript and then starts the dreamer in the background if it is due.
- Facts from the Claude Code docs (checked 2026-12-10) that shape the hooks:
  - `SessionEnd` hooks get 1.5 seconds by default and at most 60 with a per-hook `timeout`. So SessionEnd only ingests the one transcript it is given. Whether a detached child survives session exit is undocumented, so the dreamer is **also** started (detached) from `SessionStart` when due, where the session is alive. SessionStart additionally runs a catch-up ingest of anything SessionEnd missed.
  - SessionStart stdout is capped at 10,000 characters. `render` therefore caps the pinned output at 9,000 characters and each line at 200, dropping least-recently-hit facts first if the 150 lines would not fit.
  - Hooks inherit the parent environment, which is what makes `LOG_FIRST_MEMORY_DREAMER=1` a reliable recursion guard.
  - A plugin's `bin/` directory is put on the Bash tool's PATH, which is how `recall` becomes available.
  - Transcripts are deleted after `cleanupPeriodDays` (default 30), which is why the archive copy defaults to on.
  - The repo is its own single-plugin marketplace (`.claude-plugin/marketplace.json` with `"source": "./"`), installed with `/plugin marketplace add leandro-sartini/log-first-memory` then `/plugin install log-first-memory@log-first-memory`.

### Dreamer

A background job that does the work needing judgment. It is a headless agent run whose command is configurable; default `claude -p` with a small model. It uses the same `recall` CLI plus four write commands not exposed in the skill (`recall dream-write summary|fact|supersede|propose-rule`), each of which validates its input (for example, every pointer must resolve to a real event).

- **When it runs:** after `SessionEnd`, only if at least 3 sessions are un-dreamed or 24 hours have passed since the last run, and never more than one at a time (lock file). `recall dream --force` runs it on demand.
- **Model:** the default command is `claude -p --model haiku --no-session-persistence --allowedTools "Bash(recall *)"`. It is not run with `--bare`, because bare mode ignores subscription login and requires an API key.
- **No recursion:** the dreamer process sets `LOG_FIRST_MEMORY_DREAMER=1`, and hooks exit immediately when it is set. `--no-session-persistence` means a dreamer run writes no transcript. As a second guard it runs with its working directory set to `<data dir>/dreamer/`, and ingest skips the project folder that corresponds to that path. The `dream-write` commands refuse to run unless the variable is set, so the working agent cannot write to the cache.
- **Existing history:** `recall init` ingests every transcript already on disk (deterministic, no model cost). The dreamer's marker starts at install time, so old sessions are searchable but get no summaries unless the user opts in with `recall dream --backfill N` (newest N sessions). Promotion counts start from install, since there is no access log before it.
- **Bounded work:** each run handles only sessions newer than the last dreamed marker, capped at 20 sessions per run.
- **Jobs, in order:**
  1. Write a 2 to 4 sentence summary for each new session.
  2. For each promotion candidate chosen by the deterministic rule, write the fact line.
  3. Check active facts against new events; record supersessions where a newer **user** statement contradicts older turns.
  4. Look for repeated corrections and propose rules.
  5. Check active rules: if the correction a rule was created from has recurred since it became active, flag it `needs-rewording` in the proposal list. If a rule has not been relevant for 90 days, propose retiring it.
- If the dreamer command is missing or fails, everything else keeps working: ingest, search and the existing cache are deterministic. Promotion candidates wait until a dreamer run succeeds.

### Learning behaviour

1. **Detect.** A correction is a user-authored message that redirects the agent's behaviour ("don't…", "I told you…", "always…", a redo request). The dreamer finds candidates among `speaker = user` events only.
2. **Threshold.** The same correction in at least 2 different sessions becomes a proposal. A single explicit "from now on, always/never X" statement also qualifies.
3. **Propose.** A `cache` row with `kind = rule`, `status = proposed`, the rule text in one imperative sentence, and pointers to each correction.
4. **Approve.** The SessionStart hook reports pending proposals. The user runs `recall rules` (or asks the agent to show them) and approves, edits or rejects each. Approval is a CLI action recorded with a timestamp. The agent may display proposals but the skill instructs it never to approve on its own initiative, and `approve` refuses to run when `LOG_FIRST_MEMORY_DREAMER=1`.
5. **Remember rejections.** Rejected proposals stay in the table so the same rule is not proposed again.
6. **Check.** Job 5 above.

**How "the same correction" is decided.** There is no text-similarity key. On each run the dreamer is shown every existing rule row in every status, and for each correction it finds it must either attach it to an existing row (`propose-rule --matches ID --ref s:…#…`) or create a new one (`propose-rule --text "…" --ref …`). Matching is the model's judgment; the state machine around it is deterministic and tested:
- evidence attached to a `rejected` row is stored but never changes its status;
- evidence attached to an `active` row dated after its approval marks the rule `needs-rewording` (this is the recurrence check, so job 5 needs no separate mechanism);
- a new row needs refs from 2 sessions, or one ref flagged as an explicit standing instruction, to become `proposed`; below that it is stored as `candidate` and not shown to the user.

**Edit, approve, and the cap.** `recall rules edit` changes the text and leaves the status alone; a proposal still needs `approve`. Approving when 40 rules are active fails with a message listing the least recently relevant rules, and the user retires one first.

**Project identity.** A session's project is the name of the folder its transcript sits in under `~/.claude/projects/` (the harness's own slug). The current project is taken from the caller session's transcript path, falling back to the same slug computed from the working directory. Worktrees and subdirectories therefore count as separate projects in v1; `--all-projects` is the escape hatch.

### Measuring improvement

`recall stats` reports, per week: sessions and events ingested; lookups; the share of lookups that led to a `read`; average `search`/`sql` calls before a `read` within a caller session (lookups per answer); hot cache size against budget; promotions, evictions, replacements; rules proposed, approved, rejected, flagged. The README shows how to read these.

## Testing

- A fixture generator produces synthetic transcripts in the real row shape, including non-conversation row types, tool results, sidechain rows, a resumed session, a contradicted fact, and a repeated correction.
- Unit tests cover: ingest idempotency and resume; kind and speaker classification; the read-only guarantee of `sql` (attempted writes, `ATTACH`, pragmas); ranking order; promotion, eviction and budget behaviour; supersession marking; rule lifecycle including that approval is refused in dreamer mode.
- The dreamer's write commands are tested with scripted input. The model-driven part is exercised by one end-to-end smoke script the developer runs by hand, since it costs tokens.
- The final check before release is a real run: install the plugin in a scratch Claude Code profile, ingest the synthetic transcripts, and confirm a session answers a question from the log.

## Repository layout (builder may adjust)

```
README.md  LICENSE  pyproject.toml
.claude-plugin/plugin.json
hooks/hooks.json  hooks/session_start.py  hooks/session_end.py
skills/log-first-memory/SKILL.md
src/log_first_memory/   cli.py  db.py  ingest/claude_code.py  search.py  cache.py  dream.py  stats.py
tests/  fixtures/generate.py
docs/   design (this file), how-it-works.md with the diagram
```

The README credits the essay as the source of the idea and states clearly which parts are this project's additions and that those additions have not been benchmarked.

## Left to the builder

- Exact ranking function, index choices, output formatting.
- The dreamer prompt wording.
- Whether to keep a compressed copy of each original JSONL file in the data directory (default: yes, since the harness may prune old transcripts, and it makes the database fully rebuildable).
- Install instructions for non-plugin use (`pipx` or a plain clone).

## Open risks

- The transcript format is undocumented and has changed before. Ingest must be tolerant, and `doctor` should report rows it could not classify.
- The `read`-as-use signal is coarse. It may promote things that were opened and found useless. The stats command exists partly to find out.
- Correction detection by a small model will produce some bad proposals. Human approval is the safeguard; the rejection memory keeps the noise from repeating.
- Background model runs cost tokens. The run conditions and caps above bound this, and the dreamer can be disabled in config.
