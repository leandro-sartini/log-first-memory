# log-first-memory Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Claude Code plugin that keeps every session verbatim in a local SQLite log the agent can query, plus a small pinned cache and behaviour rules derived from recorded use.

**Architecture:** One Python package (`src/log_first_memory`) behind a single CLI, `recall`, exposed through the plugin's `bin/`. Deterministic code owns ingest, search, the access log, promotion, eviction and rendering. A background headless agent (the dreamer) does only the judgment work and writes through validated `dream-write` commands. Two hooks connect it to sessions.

**Tech Stack:** Python 3.10+ standard library only (`sqlite3` with FTS5, `argparse`, `json`, `subprocess`, `unittest`). No third-party packages.

**Spec:** `docs/superpowers/specs/2026-12-10-log-first-memory-design.md` (read it first; this plan does not repeat its reasoning).

## Global Constraints

- Runtime imports come from the standard library only. Tests use `unittest`; run with `python3 -m unittest discover -s tests -v`.
- Data directory: `LOG_FIRST_MEMORY_HOME`, default `~/.log-first-memory/`, mode 700. Database `memory.db`, mode 600. Pinned file `hot.md`. Config `config.json`.
- Transcripts root: `$CLAUDE_CONFIG_DIR/projects` if set, else `~/.claude/projects`.
- Agent-facing commands (`search`, `sql`, `read`, `describe`) never write to `sessions` or `events`, and never create or change the text or status of a `cache` row. The only things a lookup writes are an `access_log` row and, for `read`, the hit counters (`hits`, `last_hit_at`) of pinned entries whose source it covers. Everything else is written only by `ingest`, `dream`, `dream-write`, `rules`, `render`, `init`.
- `events` rows are never updated or deleted by any code path.
- Pointer format everywhere: `s:<first 8 chars of session id>#<seq>`.
- Every test uses a temp `LOG_FIRST_MEMORY_HOME` and synthetic transcripts from `fixtures/generate.py`. No real transcript, username, employer name or machine path may appear in the repo.
- Hooks must never fail a session: any exception is caught, exit code is 0, and nothing but the intended text goes to stdout.
- Config defaults (exact values): `bulk_chars 4000`, `promote_reads 3`, `promote_sessions 2`, `promote_window_days 30`, `evict_active_days 45`, `retire_rule_active_days 90`, `budget_lines 150`, `budget_rules 40`, `render_max_chars 9000`, `line_max_chars 200`, `sql_max_rows 200`, `sql_max_chars 20000`, `read_max_events 60`, `dream_min_sessions 3`, `dream_min_hours 24`, `dream_max_sessions 20`, `dreamer_enabled true`, `archive_transcripts true`, `dreamer_cmd ["claude","-p","--model","haiku","--no-session-persistence","--allowedTools","Bash(recall *)"]`.
- Commits are local. Nothing is pushed and no GitHub repo is created by this plan; that is a separate step the owner triggers.

## Review Focus

1. **A transcript whose last line is half-written** (the session is still open or crashed). Expected: the partial line is skipped, the byte offset stops before it, and the next ingest picks it up complete. Test in Task 2.
2. **Search text with FTS5 syntax in it** (`don't`, `s:4f2a`, `foo-bar`, `"unbalanced`, `AND`). Expected: results or an empty list, never a traceback. Test in Task 4.
3. **Two processes on the database at once** (a hook ingesting while the agent searches, or two sessions ending together). Expected: WAL mode and a busy timeout make both succeed; no `database is locked` reaches the user. Test in Task 1.
4. **A Python build without FTS5.** Expected: `recall init` and `recall doctor` say so in one plain sentence and exit non-zero; no stack trace. Test in Task 9.
5. **Very large inputs** (a 5 MB tool result, a transcript of hundreds of MB, a `sql` that selects everything). Expected: ingest streams line by line, and `search`/`read`/`sql` output stays under the configured caps with a truncation notice. Tests in Tasks 2 and 3.

**Human checkpoints** (no more than three dependent tasks without one): after Task 3 (log + tools work on synthetic data), after Task 6 (cache and rules), after Task 9 (installed plugin), then final review after Task 10.

---

## File map

```
bin/recall                         executable shim: adds ../src to sys.path, calls cli.main()
.claude-plugin/plugin.json         {"name":"log-first-memory", version, description, author}
.claude-plugin/marketplace.json    single-plugin marketplace, source "./"
hooks/hooks.json                   SessionStart + SessionEnd -> recall hook ...
skills/log-first-memory/SKILL.md    when and how the agent looks things up
src/log_first_memory/
  paths.py        data dir, file paths, project slug
  config.py       DEFAULTS + load()
  db.py           connect(), schema, meta key/value
  refs.py         parse_ref / format_ref / resolve_session
  ingest/claude_code.py   transcript rows -> events
  access.py       caller_session(), log()
  query.py        run_sql, read_window, describe
  search.py       search(), score()
  cache.py        candidates, hits, eviction, budget, supersede, render
  rules.py        rule state machine
  dreamwrite.py   validated writes for the dreamer
  dream.py        due check, prompt, subprocess runner
  stats.py        weekly figures
  doctor.py       environment checks
  hooks.py        session_start(), session_end()
  cli.py          argparse wiring only
fixtures/generate.py               synthetic transcript generator
tests/test_*.py                    one file per module
README.md  LICENSE (MIT)  pyproject.toml  docs/how-it-works.md
```

---

### Task 1: Scaffold, paths, config, database

**Files:**
- Create: `pyproject.toml`, `LICENSE`, `.gitignore`, `src/log_first_memory/{__init__,paths,config,db,refs}.py`, `tests/{__init__,helpers,test_db,test_refs}.py`

**Interfaces (produces):**
- `paths.home() -> Path` (creates dir, chmod 700), `paths.db_path()`, `paths.hot_path()`, `paths.config_path()`, `paths.archive_dir()`, `paths.dreamer_cwd()`, `paths.transcripts_root() -> Path`, `paths.project_slug(cwd: str) -> str` (every non-alphanumeric character becomes `-`).
- `config.DEFAULTS: dict`, `config.load() -> dict` (defaults overlaid by `config.json`; unknown keys ignored; unreadable file falls back to defaults).
- `db.connect(readonly: bool = False) -> sqlite3.Connection`. Row factory `sqlite3.Row`. Read-write: creates schema if missing, `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, chmod 600. Read-only: `file:<path>?mode=ro` URI plus `PRAGMA query_only=ON`.
- `db.get_meta(conn, key, default=None) -> str | None`, `db.set_meta(conn, key, value)`.
- `db.FTS5_AVAILABLE() -> bool`.
- `refs.format_ref(session_id: str, seq: int) -> str`, `refs.parse_ref(ref: str) -> tuple[str, int]` (prefix, seq; raises `ValueError` on bad form), `refs.resolve_session(conn, prefix: str) -> str` (raises `LookupError("no session matches …")` or `LookupError("ambiguous: N sessions match …")`).
- `tests/helpers.py`: `class TempHome(unittest.TestCase)` whose `setUp` points `LOG_FIRST_MEMORY_HOME` and `CLAUDE_CONFIG_DIR` at temp dirs and clears `CLAUDE_CODE_SESSION_ID` and `LOG_FIRST_MEMORY_DREAMER`.

Schema (exact table and column names; add indexes as needed):

```sql
sessions(id TEXT PRIMARY KEY, project TEXT, cwd TEXT, started_at TEXT, ended_at TEXT,
         event_count INTEGER, source_path TEXT, is_dreamer INTEGER DEFAULT 0)
events(id INTEGER PRIMARY KEY, session_id TEXT, seq INTEGER, ts TEXT, uuid TEXT,
       block INTEGER, kind TEXT, speaker TEXT, tool TEXT, text TEXT,
       bulk INTEGER, sidechain INTEGER, UNIQUE(uuid, block), UNIQUE(session_id, seq))
ingest_state(source_path TEXT PRIMARY KEY, byte_offset INTEGER, mtime REAL)
events_fts      -- FTS5(text, content='events', content_rowid='id'); rows only where bulk=0
events_fts_all  -- FTS5(text, content='events', content_rowid='id'); every row
summaries(session_id TEXT PRIMARY KEY, summary TEXT, created_at TEXT)
access_log(id INTEGER PRIMARY KEY, ts TEXT, session_id_caller TEXT, tool TEXT, query TEXT,
           hit_session_id TEXT, seq_from INTEGER, seq_to INTEGER, used INTEGER)
supersessions(old_session_id TEXT, old_seq INTEGER, new_session_id TEXT, new_seq INTEGER,
              note TEXT, created_at TEXT)
cache(id INTEGER PRIMARY KEY, kind TEXT, scope TEXT, text TEXT, source_refs TEXT,  -- JSON list
      hits INTEGER DEFAULT 0, last_hit_at TEXT, status TEXT, created_at TEXT, approved_at TEXT)
cache_touch(cache_id INTEGER, session_id TEXT, ts TEXT, UNIQUE(cache_id, session_id))
meta(key TEXT PRIMARY KEY, value TEXT)
```

(`uuid` is unique per transcript row, and one row yields several events, hence `UNIQUE(uuid, block)`. This refines the spec's `uuid UNIQUE`.)

- [ ] **Step 1: Write failing tests** in `tests/test_db.py` and `tests/test_refs.py`:
  - `test_schema_created`: after `connect()`, all eleven names above exist in `sqlite_master`.
  - `test_permissions`: `stat(home).st_mode & 0o777 == 0o700`, `stat(db).st_mode & 0o777 == 0o600`.
  - `test_readonly_rejects_write`: `connect(readonly=True).execute("INSERT INTO meta VALUES('a','b')")` raises `sqlite3.OperationalError`.
  - `test_concurrent_writers`: two threads each open `connect()` and insert 200 `meta` rows in separate transactions; both finish, 400 rows present. (Review Focus 3)
  - `test_config_overlay`: `config.json` with `{"budget_lines": 10, "junk": 1}` gives `load()["budget_lines"] == 10` and `load()["promote_reads"] == 3`.
  - `test_project_slug`: `project_slug("/Users/ana/My Proj.v2") == "-Users-ana-My-Proj-v2"`.
  - `test_ref_roundtrip`: `parse_ref(format_ref("4f2a9c1e-aaaa", 118)) == ("4f2a9c1e", 118)`; `parse_ref("nope")` raises `ValueError`.
  - `test_resolve_session_ambiguous`: two sessions sharing a prefix raise `LookupError` containing `"ambiguous"`.
- [ ] **Step 2:** Run `python3 -m unittest discover -s tests -v`. Expected: import errors.
- [ ] **Step 3:** Implement the five modules to the interfaces above. `pyproject.toml`: name `log-first-memory`, version `0.1.0`, `requires-python = ">=3.10"`, `[project.scripts] recall = "log_first_memory.cli:main"`, src layout, no dependencies.
- [ ] **Step 4:** Run the tests. Expected: all pass.
- [ ] **Step 5:** `git init -b main`, then commit: `feat: scaffold, schema and data directory`.

---

### Task 2: Synthetic transcripts and ingest

**Files:**
- Create: `fixtures/generate.py`, `src/log_first_memory/ingest/{__init__,claude_code}.py`, `tests/test_ingest.py`

**Interfaces:**
- Consumes: `db.connect`, `paths.*`, `config.load`.
- Produces:
  - `fixtures.generate.write_corpus(root: Path) -> dict` writing transcripts under `root/projects/<slug>/<session-id>.jsonl` and returning the ids it made, keyed by scenario name: `basic`, `resumed`, `contradiction_old`, `contradiction_new`, `correction_a`, `correction_b`, `bulk`, `other_project`. Also `fixtures.generate.row(type, content, **over) -> dict` for building single rows in tests.
  - `ingest.claude_code.classify(row: dict) -> list[dict]` (zero or more event dicts with `kind, speaker, tool, text, block`).
  - `ingest.claude_code.ingest_file(conn, path: Path) -> int` (new events written).
  - `ingest.claude_code.ingest_all(conn, root: Path | None = None) -> dict` with keys `files`, `events`, `unclassified`.

Row shape the generator must reproduce (field names only): every row has `type`, `uuid`, `parentUuid`, `timestamp` (ISO 8601 UTC), `sessionId`, `cwd`, `isSidechain`. Conversation rows (`type` in `user`, `assistant`, `system`) have `message: {role, content}` where `content` is a string or a list of blocks: `{"type":"text","text":…}`, `{"type":"thinking","thinking":…}`, `{"type":"tool_use","id":…,"name":…,"input":{…}}`, `{"type":"tool_result","tool_use_id":…,"content": str | [{"type":"text","text":…}]}`. `system` rows carry `content` at top level. The corpus must also include rows of type `api-request`, `file-history-snapshot`, `mode` and one invented type `future-thing`, which ingest must skip.

Classification rules:

| Row | Block | kind | speaker | tool | text |
|---|---|---|---|---|---|
| user | string or `text` | `user_text` | `user` | | the text |
| user | `tool_result` | `tool_result` | `tool` | | content flattened to text |
| assistant | `text` | `assistant_text` | `agent` | | the text |
| assistant | `thinking` | `thinking` | `agent` | | the thinking text |
| assistant | `tool_use` | `tool_use` | `agent` | `name` | `json.dumps(input)` |
| system | | `system` | `agent` | | content |

`user` rows with `isMeta: true` are stored with speaker `tool` (they are harness-injected, not typed by the person). `bulk = 1` when kind is `tool_result` or `thinking`, or `len(text) > bulk_chars`. Empty text yields no event. Project is the transcript's parent folder name. A file whose parent folder equals `project_slug(str(paths.dreamer_cwd()))` is skipped entirely. When `archive_transcripts` is true, each ingested file is copied gzip-compressed to `archive_dir()/<project>/<session>.jsonl.gz` whenever it has grown.

- [ ] **Step 1: Write failing tests** in `tests/test_ingest.py`:
  - `test_counts_and_kinds`: ingesting `basic` yields the exact kinds, speakers and `seq` order the generator documents for it; `sessions.event_count` matches.
  - `test_tool_result_is_not_user`: no event from a `tool_result` block has `speaker == "user"`.
  - `test_meta_user_row_is_not_user`: an `isMeta` user row has `speaker == "tool"`.
  - `test_skips_unknown_types`: `ingest_all(...)["unclassified"]` counts only `future-thing` rows; no exception.
  - `test_idempotent`: a second `ingest_all` returns `events == 0` and row counts are unchanged.
  - `test_resume_appends`: append two rows to the `resumed` file, ingest again, `seq` continues from the previous maximum and `ended_at` moves.
  - `test_partial_last_line`: append half a JSON line without newline; ingest writes nothing for it and `byte_offset` stays before it; completing the line and re-ingesting adds it. (Review Focus 1)
  - `test_bulk_flag_and_fts`: a 5 MB tool result is stored whole, `bulk == 1`, is absent from `events_fts` and present in `events_fts_all`. (Review Focus 5)
  - `test_dreamer_folder_skipped`: a transcript under the dreamer slug produces no session.
  - `test_archive_copy`: the `.jsonl.gz` exists and decompresses to the source bytes.
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement the generator, then ingest. Read files in binary from `byte_offset`, line by line; never load a whole file. Insert with `INSERT OR IGNORE` on `(uuid, block)`; assign `seq` as `max(seq)+1` per session inside one transaction per file; maintain both FTS tables in the same transaction.
- [ ] **Step 4:** Run; all pass.
- [ ] **Step 5:** Commit: `feat: synthetic corpus and Claude Code transcript ingest`.

---

### Task 3: Access log and the read tools (`describe`, `read`, `sql`)

**Files:**
- Create: `src/log_first_memory/{access,query,cli}.py`, `bin/recall`, `tests/{test_query,test_cli}.py`

**Interfaces:**
- Consumes: Task 1 and 2 interfaces.
- Produces:
  - `access.caller_session() -> str` (`CLAUDE_CODE_SESSION_ID` or `""`).
  - `access.log(tool: str, query: str, hit_session_id: str | None = None, seq_from: int | None = None, seq_to: int | None = None, used: int = 0) -> None`. Opens its own read-write connection. Does nothing when `LOG_FIRST_MEMORY_DREAMER=1`. Swallows database errors (a lookup must not fail because logging failed).
  - `query.describe() -> str`, `query.read_window(session: str, seq_from: int, seq_to: int) -> str`, `query.run_sql(statement: str) -> str`.
  - `cli.main(argv: list[str] | None = None) -> int` with subcommands `describe`, `read <session> <from>-<to>`, `sql "<statement>"`, `ingest [--path FILE]`. Errors print one line to stderr and return 2.
  - `bin/recall`: `#!/usr/bin/env python3`, inserts `<repo>/src` into `sys.path`, `sys.exit(main())`; mode 755.

Behaviour:
- `read_window` resolves the session prefix, caps the window at `read_max_events` (prints `… truncated at 60 events; continue from <seq>`), prints each event as `#<seq> <ts> <speaker>/<kind>[ <tool>]` followed by the verbatim text, and logs `tool="read", used=1` with the range actually returned.
- `run_sql` uses a read-only connection and `conn.set_authorizer` allowing only `SQLITE_SELECT`, `SQLITE_READ`, `SQLITE_FUNCTION` and `SQLITE_RECURSIVE`; anything else returns `SQLITE_DENY`. More than one statement is rejected. Output is a header line plus tab-separated rows, capped at `sql_max_rows` and `sql_max_chars`, ending with `… truncated (N more rows)` when cut. Logs `tool="sql"`, hit columns NULL, `used=0`.
- `describe` prints each table's columns, its row count, the overall date range, one sample row per table with long text cut to 80 characters, and the pointer format.

- [ ] **Step 1: Write failing tests:**
  - `test_read_verbatim`: output for a known window contains the fixture's exact text for each seq.
  - `test_read_logs_use`: one `access_log` row with `tool="read"`, `used=1`, the right session and range, and `session_id_caller` equal to the `CLAUDE_CODE_SESSION_ID` set in the test.
  - `test_read_cap`: a 200-event window returns 60 events and the truncation notice.
  - `test_sql_select`: `SELECT count(*) FROM events` returns the fixture's count.
  - `test_sql_rejects_writes`: each of `DELETE FROM events`, `UPDATE cache SET text='x'`, `INSERT INTO meta VALUES('a','b')`, `DROP TABLE events`, `ATTACH DATABASE '/tmp/x' AS x`, `PRAGMA journal_mode=DELETE`, `SELECT 1; DELETE FROM events` returns an error string and the row count of `events` is unchanged.
  - `test_sql_caps`: `SELECT * FROM events` over the bulk fixture stays under 20,000 characters and ends with the truncation notice. (Review Focus 5)
  - `test_dreamer_lookups_not_logged`: with `LOG_FIRST_MEMORY_DREAMER=1`, a `read` adds no `access_log` row.
  - `test_cli_bad_session`: `main(["read","zzzz","1-5"])` returns 2 and prints `no session matches`.
  - `test_bin_shim`: `subprocess.run([repo/"bin/recall","describe"])` exits 0 with the temp home.
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run; all pass.
- [ ] **Step 5:** Commit: `feat: describe, read and read-only sql tools with access log`.

**Checkpoint:** show the owner `recall describe`, a `read` and a `sql` against the synthetic corpus.

---

### Task 4: Search

**Files:**
- Create: `src/log_first_memory/search.py`, `tests/test_search.py`
- Modify: `src/log_first_memory/cli.py` (add `search`)

**Interfaces:**
- Produces:
  - `@dataclass Hit: session_id, seq, ts, speaker, kind, project, snippet, superseded_by: str | None, score: float`
  - `search.search(text: str, project: str | None = None, all_projects: bool = False, include_bulk: bool = False, speaker: str | None = None, since: str | None = None, limit: int = 10) -> list[Hit]`
  - `search.score(bm25: float, age_days: float, speaker: str) -> float` (higher is better)
  - `search.to_match(text: str) -> str`
  - CLI: `recall search <text> [--project P | --all-projects] [--all] [--speaker user|agent|tool] [--since YYYY-MM-DD] [--limit N]`

Behaviour:
- `to_match` splits on whitespace, strips double quotes, wraps each remaining token in double quotes, and joins with spaces (implicit AND). An empty result means "return no hits" without querying.
- Default project is the caller session's project (looked up from `sessions` by `CLAUDE_CODE_SESSION_ID`), else `project_slug(os.getcwd())`. If the default scope returns nothing, search runs once more across all projects and the output's first line says `no matches in this project; showing all projects`.
- `score = (-bm25) * recency * speaker_weight`, with `recency = 1 / (1 + age_days / 90)` and `speaker_weight` user 1.5, agent 1.0, tool 0.7. Fetch the top 50 by bm25, rescore, return `limit`.
- `superseded_by` is the newest `supersessions` row whose `(old_session_id, old_seq)` equals the hit; formatted as a pointer.
- CLI output per hit: `s:<id8>#<seq>  <date>  <speaker>  <snippet>` and, when set, an indented `superseded by s:…#…: <note>`. Session summaries, when present, print once per session under its first hit.
- Logs `tool="search"`, `used=0`.

- [ ] **Step 1: Write failing tests:**
  - `test_finds_and_points`: a known phrase returns the expected `(session_id, seq)` first.
  - `test_default_excludes_bulk` and `test_all_includes_bulk` using a phrase that occurs only inside the bulk tool result.
  - `test_project_scope_and_fallback`: a phrase only in `other_project` returns it with the fallback notice.
  - `test_speaker_filter`.
  - `test_ranking`: with `b = -5.0` (SQLite's bm25 is more negative for better matches), `score(b, 1, "user") > score(b, 1, "agent") > score(b, 1, "tool")` and `score(b, 1, "user") > score(b, 400, "user")`; and end to end, of two equally matching fixture events the newer user statement ranks first.
  - `test_superseded_marker`: after inserting a `supersessions` row, the old hit carries `superseded_by`.
  - `test_hostile_input`: each of `don't`, `s:4f2a`, `foo-bar`, `"unbalanced`, `AND`, `NEAR(`, `*`, `""` and an empty string returns a list without raising. (Review Focus 2)
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run; all pass.
- [ ] **Step 5:** Commit: `feat: ranked full-text search with supersession markers`.

---

### Task 5: Hot cache (promotion, hits, eviction, budget, render)

**Files:**
- Create: `src/log_first_memory/cache.py`, `tests/test_cache.py`
- Modify: `src/log_first_memory/query.py` (`read_window` calls `cache.record_read_hits`), `cli.py` (add `render`)

**Interfaces:**
- Produces:
  - `@dataclass Candidate: session_id, seq_from, seq_to, reads: int, sessions: int, project: str`
  - `cache.candidates(conn, now: datetime) -> list[Candidate]`
  - `cache.add_fact(conn, text: str, refs: list[str], scope: str) -> int`
  - `cache.record_read_hits(conn, session_id: str, seq_from: int, seq_to: int) -> None`
  - `cache.touch(conn, cache_id: int, session_id: str) -> None`
  - `cache.active_days_since(conn, ts: str) -> int`
  - `cache.evict_stale(conn, now: datetime) -> list[int]`
  - `cache.supersede(conn, old_ref: str, new_ref: str, note: str) -> list[int]` (ids of facts marked `replaced`)
  - `cache.render(conn, project: str | None = None) -> str`, `cache.write_hot(conn) -> None`

Behaviour:
- `candidates`: take `access_log` rows with `tool="read"`, `used=1`, `ts` within `promote_window_days`. Merge overlapping or adjacent ranges per `hit_session_id` into clusters. A cluster qualifies when it has at least `promote_reads` rows and at least `promote_sessions` distinct non-empty `session_id_caller` values. Exclude clusters already covered by a source ref of an `active`, `evicted` or `replaced` fact created within the window.
- `add_fact`: every ref must resolve to an existing event or `ValueError`. Text is collapsed to one line and cut to `line_max_chars`. Inserts `status="active"`, `last_hit_at=now`. If active facts plus active rules would exceed `budget_lines`, the active fact with the oldest `last_hit_at` becomes `evicted` first. Calls `write_hot`.
- `record_read_hits`: for each active entry with a source ref inside the range, `hits += 1`, `last_hit_at = now`.
- `touch`: one hit per `(cache_id, session_id)`, enforced by `cache_touch`.
- `active_days_since`: number of distinct calendar days after `ts` that have at least one non-dreamer session start.
- `evict_stale`: active facts with `active_days_since(last_hit_at) >= evict_active_days` become `evicted`.
- `supersede`: inserts the `supersessions` row after validating both refs and that the new event is later than the old; any active fact with a source ref equal to `old_ref` becomes `replaced`.
- `render`: header line `# log-first-memory: pinned (verify details with recall read <pointer>)`, then `## Rules` (active and `needs-rewording` rules, global then project), then `## Facts` ordered by `last_hit_at` descending; each line `- <text> [<first ref>]`. If the result exceeds `render_max_chars`, drop facts from the end until it fits and append `(+N more facts: recall sql "SELECT text FROM cache WHERE status='active'")`. `project=None` renders everything; `write_hot` writes that to `hot.md`.

- [ ] **Step 1: Write failing tests:**
  - `test_candidate_needs_three_reads_two_sessions`: 3 reads from 1 caller gives none; 2 reads from 2 callers gives none; 3 reads from 2 callers gives one candidate with the merged range.
  - `test_empty_caller_does_not_count`: 3 reads, callers `""`, `""`, `"a"` gives none.
  - `test_window`: reads older than 30 days are ignored.
  - `test_add_fact_requires_real_ref`: `add_fact(conn, "x", ["s:deadbeef#1"], "global")` raises `ValueError`.
  - `test_budget_evicts_oldest`: with `budget_lines=3` and three active facts, adding a fourth leaves three active and the one with the oldest `last_hit_at` is `evicted`.
  - `test_rules_never_evicted_by_budget`.
  - `test_read_refreshes_pinned_fact`: `read_window` over a fact's source range increments `hits`.
  - `test_touch_once_per_session`.
  - `test_evict_uses_active_days`: last hit 100 calendar days ago with sessions on only 10 distinct days since stays active; with sessions on 45 distinct days it is evicted.
  - `test_supersede_replaces_fact` and `test_supersede_rejects_older_new_ref`.
  - `test_render_order_scope_and_cap`: rules before facts; a fact scoped to another project is absent when `project` is given; with `render_max_chars=300` the output is at most 300 characters plus the `(+N more facts…)` line.
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run; all pass.
- [ ] **Step 5:** Commit: `feat: use-sized hot cache with eviction, supersession and render`.

---

### Task 6: Rules and the dreamer's write commands

**Files:**
- Create: `src/log_first_memory/{rules,dreamwrite}.py`, `tests/{test_rules,test_dreamwrite}.py`
- Modify: `cli.py` (add `rules …`, `dream-write …`)

**Interfaces:**
- Produces (`rules.py`):
  - `rules.propose(conn, ref: str, text: str | None = None, matches: int | None = None, standing: bool = False, scope: str = "global") -> tuple[int, str]` returning `(id, status)`
  - `rules.approve(conn, rule_id: int) -> None`, `rules.reject(conn, rule_id)`, `rules.edit(conn, rule_id, text)`, `rules.retire(conn, rule_id)`
  - `rules.listing(conn, statuses: list[str] | None = None) -> list[sqlite3.Row]`
  - `rules.pending_count(conn) -> int` (`proposed` plus `needs-rewording`)
  - `class RuleError(Exception)`
- Produces (`dreamwrite.py`), each returning a one-line confirmation string and raising `ValueError` with a plain message on invalid input:
  - `summary(session: str, text: str)`, `fact(text: str, refs: list[str], scope: str)`, `supersede(old_ref, new_ref, note)`, `propose_rule(ref, text=None, matches=None, standing=False, scope="global")`, `touch(cache_id: int, session: str)`, `retire_suggest(rule_id: int)`
- CLI: `recall rules [list|approve ID|reject ID|edit ID "<text>"|retire ID]`; `recall dream-write summary|fact|supersede|propose-rule|touch|retire-suggest …`.

State machine for `propose`:
- `ref` must resolve to an event with `speaker == "user"`, else `RuleError("evidence must be a user message")`.
- New row (`text` given): status `candidate`, source refs `[ref]`. If `standing` is true it is `proposed` at once.
- `matches` given: append the ref if new, then by current status:
  - `candidate`: becomes `proposed` once its refs span at least 2 distinct sessions.
  - `proposed`: unchanged.
  - `rejected`, `retired`: unchanged (evidence stored, never resurfaces).
  - `active`: if the ref's event `ts` is later than `approved_at`, becomes `needs-rewording`.
  - `needs-rewording`: unchanged.
- `approve`: allowed from `proposed` and `needs-rewording`; refused with `RuleError` when `LOG_FIRST_MEMORY_DREAMER=1`; refused when active plus needs-rewording rules already number `budget_rules`, with a message naming the three rules with the oldest `last_hit_at`; sets `approved_at`, `last_hit_at`, calls `cache.write_hot`.
- `edit`: changes text only, any status. `reject`: from `candidate`, `proposed`. `retire`: from `active`, `needs-rewording`.
- `retire_suggest`: an `active` rule with `active_days_since(last_hit_at) >= retire_rule_active_days` gets `meta` key `retire_suggest:<id>`; `recall rules list` shows it under "Suggested for retirement".
- Every `dream-write` subcommand exits 2 with `dream-write is only available to the dreamer` unless `LOG_FIRST_MEMORY_DREAMER=1`. `dreamwrite.summary` requires an existing non-dreamer session and non-empty text of at most 600 characters. `dreamwrite.fact` requires that at least one ref falls inside a current `cache.candidates` cluster, else `ValueError("no promotion candidate covers these refs")`; this is what keeps promotion decisions deterministic.

- [ ] **Step 1: Write failing tests:**
  - `test_evidence_must_be_user`: a ref to a `tool_result` or assistant event raises `RuleError`.
  - `test_two_sessions_to_proposed`: first propose gives `candidate`; `matches` with a ref from the same session stays `candidate`; from a second session gives `proposed`. (Use `correction_a` and `correction_b`.)
  - `test_standing_instruction_proposes_at_once`.
  - `test_rejected_stays_rejected`: more evidence on a rejected rule leaves it `rejected` and `pending_count` unchanged.
  - `test_recurrence_flags_active_rule`: evidence dated after approval gives `needs-rewording`; evidence dated before leaves `active`.
  - `test_approve_refused_for_dreamer`.
  - `test_rule_cap`: with `budget_rules=2` and two active, approving a third raises `RuleError` listing rule ids.
  - `test_edit_keeps_status`.
  - `test_approved_rule_is_rendered`: appears under `## Rules` in `hot.md`.
  - `test_dream_write_guard`: `main(["dream-write","summary",…])` returns 2 without the env var.
  - `test_fact_needs_candidate`: `dreamwrite.fact` raises without a covering candidate and succeeds with one.
  - `test_summary_validation`: unknown session and a 601-character text both raise.
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run; all pass.
- [ ] **Step 5:** Commit: `feat: rule proposals with approval, and validated dreamer writes`.

**Checkpoint:** walk the owner through the cache and rule lifecycle on synthetic data using the CLI only.

---

### Task 7: Dreamer runner

**Files:**
- Create: `src/log_first_memory/dream.py`, `src/log_first_memory/dreamer_prompt.md`, `tests/test_dream.py`, `tests/fake_dreamer.py`
- Modify: `cli.py` (add `dream [--force] [--backfill N]`)

**Interfaces:**
- Produces:
  - `dream.pending_sessions(conn, limit: int) -> list[str]` (non-dreamer sessions with `ended_at` later than meta `dreamed_through`, oldest first)
  - `dream.is_due(conn, now: datetime) -> bool`
  - `dream.build_prompt(conn, sessions: list[str]) -> str`
  - `dream.run(force: bool = False, backfill: int = 0) -> int` (0 ok, 1 skipped, 2 failed)
  - `dream.spawn_detached() -> None`
- Meta keys: `installed_at` (set by `init`), `dreamed_through` (starts equal to `installed_at`), `last_dream_at`, `last_dream_status`.

Behaviour:
- `is_due`: `dreamer_enabled` and (`len(pending_sessions) >= dream_min_sessions` or (`pending_sessions` non-empty and hours since `last_dream_at` `>= dream_min_hours`)).
- `run`: exit 1 if not due and not forced. Take an exclusive lock on `home()/dream.lock` with `fcntl.flock(LOCK_EX | LOCK_NB)`; if held, exit 1. Run `cache.evict_stale` first (deterministic). Build the prompt, then `subprocess.run(config["dreamer_cmd"] + [prompt], cwd=paths.dreamer_cwd(), env={**os.environ, "LOG_FIRST_MEMORY_DREAMER": "1", "PATH": <repo bin dir prepended>}, timeout=900, capture_output=True)`. On exit code 0 advance `dreamed_through` to the newest handled session's `ended_at`; otherwise leave it and store the last 500 characters of stderr in `last_dream_status`. A missing executable (`FileNotFoundError`) is exit 2 with status `dreamer command not found`. `backfill=N` replaces the session list with the newest N sessions lacking a summary and does not move `dreamed_through`.
- `spawn_detached`: `subprocess.Popen([sys.executable, <bin/recall>, "dream"], start_new_session=True, stdin/stdout/stderr=DEVNULL)`.
- `build_prompt` fills `dreamer_prompt.md` with: the session ids to process and their event counts; current promotion candidates as pointers; every `cache` row with `kind="rule"` in any status as `id | status | text`; active facts as `id | text | refs`. The prompt file states the five jobs from the spec in order, the exact `recall dream-write` command for each, that evidence for rules must be user messages, that it must attach to an existing rule with `--matches` whenever one fits, and that it must stop after the listed sessions.
- `tests/fake_dreamer.py` is a script that ignores its prompt argument and executes a fixed list of `recall dream-write` commands read from the `FAKE_DREAMER_SCRIPT` env var (a JSON file), exiting with `FAKE_DREAMER_EXIT` (default 0). Tests set `dreamer_cmd` to `[sys.executable, "tests/fake_dreamer.py"]`.

- [ ] **Step 1: Write failing tests:**
  - `test_due_by_count` (3 pending), `test_due_by_age` (1 pending, last run 25 h ago), `test_not_due` (1 pending, last run 1 h ago), `test_disabled`.
  - `test_cap`: 30 pending, `build_prompt` lists 20.
  - `test_run_advances_marker`: fake dreamer writes a summary; `summaries` has the row; `dreamed_through` advanced; `last_dream_status == "ok"`.
  - `test_failure_keeps_marker`: `FAKE_DREAMER_EXIT=1` leaves `dreamed_through` unchanged and returns 2.
  - `test_missing_command`: `dreamer_cmd=["definitely-not-a-binary"]` returns 2 with the stated status and no exception.
  - `test_lock`: with the lock held by the test, `run(force=True)` returns 1.
  - `test_env_guard_passed`: the fake dreamer records its environment; `LOG_FIRST_MEMORY_DREAMER == "1"`.
  - `test_evict_runs_even_if_dreamer_fails`.
  - `test_backfill_does_not_move_marker`.
  - `test_prompt_contents`: contains each pending session's pointer prefix, every rule id including a rejected one, and each `dream-write` subcommand name.
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement, and write `dreamer_prompt.md` (under 120 lines).
- [ ] **Step 4:** Run; all pass.
- [ ] **Step 5:** Commit: `feat: background dreamer runner with lock, caps and failure handling`.

---

### Task 8: Stats

**Files:**
- Create: `src/log_first_memory/stats.py`, `tests/test_stats.py`
- Modify: `cli.py` (add `stats [--weeks N]`)

**Interfaces:**
- Produces: `stats.weekly(conn, weeks: int = 8) -> list[dict]`, `stats.format_table(rows: list[dict]) -> str`.
- Each dict has exactly: `week` (ISO `YYYY-Wxx`), `sessions`, `events`, `lookups`, `read_share` (reads ÷ lookups, 0.0 when no lookups), `lookups_per_answer`, `cache_active`, `promoted`, `evicted`, `replaced`, `rules_proposed`, `rules_approved`, `rules_rejected`, `rules_flagged`.
- `lookups_per_answer`: within each caller session, order `access_log` rows by time; for each `read`, count the `search`/`sql` rows since the previous `read` (or session start); the figure is the mean of those counts, `None` when there were no reads. Rows with an empty caller are excluded from this figure only.

- [ ] **Step 1: Write failing tests:** `test_week_buckets` (events on both sides of an ISO week boundary land in the right weeks), `test_read_share` (4 lookups of which 1 read gives 0.25), `test_lookups_per_answer` (search, search, read, sql, read gives 1.5), `test_empty_db` (returns rows of zeros, prints a table, no exception).
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement. Cache and rule counts per week come from `created_at`, `approved_at` and a new `cache_events(cache_id, ts, event)` table written by `cache.py` and `rules.py` on each status change; add that table to the schema in `db.py` and the two one-line inserts in those modules as part of this task.
- [ ] **Step 4:** Run the whole suite; all pass.
- [ ] **Step 5:** Commit: `feat: weekly stats for measuring improvement`.

---

### Task 9: Hooks, init, doctor, skill, plugin packaging

**Files:**
- Create: `src/log_first_memory/{hooks,doctor}.py`, `hooks/hooks.json`, `.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, `skills/log-first-memory/SKILL.md`, `tests/{test_hooks,test_doctor}.py`
- Modify: `cli.py` (add `hook session-start|session-end`, `init`, `doctor`)

**Interfaces:**
- Produces: `hooks.session_start(payload: dict) -> str` (text for stdout), `hooks.session_end(payload: dict) -> None`, `doctor.check() -> list[tuple[str, bool, str]]` (name, ok, message), `doctor.init() -> int`.
- CLI: `recall hook session-start` and `recall hook session-end` read the hook JSON from stdin, always exit 0.

Behaviour:
- Hook payload fields used: `session_id`, `transcript_path`, `cwd`, `source` (start), `reason` (end).
- Both hooks return immediately (empty output) when `LOG_FIRST_MEMORY_DREAMER=1`.
- `session_start`: if the database does not exist, output `log-first-memory is installed but not initialised. Run: recall init`. Otherwise run `ingest_all` limited to files whose mtime changed (catch-up, must stay under 2 seconds on the synthetic corpus), call `dream.spawn_detached()` if `dream.is_due`, and return `cache.render(conn, project=project_slug(cwd))` followed, when `rules.pending_count > 0`, by `N rule proposal(s) are waiting for the user's decision. Tell the user, and show them with: recall rules`. Output never exceeds 9,900 characters.
- `session_end`: `ingest_file` for `transcript_path` if it exists, then `dream.spawn_detached()` if due.
- `hooks/hooks.json`:

```json
{
  "hooks": {
    "SessionStart": [{ "hooks": [{ "type": "command", "command": "\"${CLAUDE_PLUGIN_ROOT}/bin/recall\" hook session-start", "timeout": 20 }] }],
    "SessionEnd":   [{ "hooks": [{ "type": "command", "command": "\"${CLAUDE_PLUGIN_ROOT}/bin/recall\" hook session-end", "timeout": 30 }] }]
  }
}
```

- `.claude-plugin/plugin.json`: `name "log-first-memory"`, `version "0.1.0"`, a one-sentence `description`, `author.name`. `.claude-plugin/marketplace.json`: `name "log-first-memory"`, `owner.name`, `plugins: [{"name":"log-first-memory","source":"./"}]`.
- `doctor.check` items: Python `>= 3.10`; FTS5 available; data dir mode 700 and database mode 600; transcripts root exists and how many transcripts it holds; database initialised with counts; `unclassified` rows seen at last ingest; whether `claude` is on PATH (warning only, "the dreamer will not run"); `cleanupPeriodDays` note that transcripts older than the harness's retention are gone unless archived. Exit non-zero only if Python or FTS5 fails.
- `init`: fails with `This Python's SQLite has no FTS5 support; log-first-memory needs it. Try a python.org or Homebrew Python.` when FTS5 is missing. Otherwise creates the database, sets `installed_at` and `dreamed_through` to now, runs `ingest_all` with a progress line every 50 files, writes `hot.md`, prints totals.
- `SKILL.md` frontmatter: `name: log-first-memory`, `description:` one sentence starting "Use when" and naming the triggers (the user refers to earlier work, a past decision, "like last time", a previous error; or before asking the user something they may already have answered). Body, under 80 lines: the pinned block is a cache and each line's pointer is the proof; the lookup order (`recall search`, then `recall read` on the best pointer; `recall sql` for questions about dates, counts or sequences; `recall describe` once before writing SQL); prefer the newest statement and heed `superseded by`; user statements outrank the agent's past claims; quote the pointer when relying on a recalled fact; never run `recall rules approve` or `reject` unless the user has just said to in their own words; never write to the data directory by hand.

- [ ] **Step 1: Write failing tests:**
  - `test_start_uninitialised_message`.
  - `test_start_renders_project_scope`: output has the global fact and the current project's fact, not another project's.
  - `test_start_reports_proposals`.
  - `test_start_output_cap`: 150 long facts give output of at most 9,900 characters.
  - `test_start_catches_up`: a transcript added after `init` is ingested by `session_start`.
  - `test_end_ingests_given_transcript`.
  - `test_hooks_noop_for_dreamer`: with the env var set, both do nothing and the database is unchanged.
  - `test_hook_cli_never_fails`: `recall hook session-start` with stdin `not json` exits 0 with empty stdout; same with a payload whose `transcript_path` does not exist.
  - `test_hooks_json_valid`: the file parses and both commands contain `${CLAUDE_PLUGIN_ROOT}/bin/recall`.
  - `test_manifests_valid`: both JSON files parse and have the required keys.
  - `test_init_without_fts5`: with `db.FTS5_AVAILABLE` patched to `False`, `init()` returns non-zero and prints the sentence above with no traceback. (Review Focus 4)
  - `test_doctor_reports`: on a healthy temp home every required check is ok.
- [ ] **Step 2:** Run; expected failures.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the whole suite; all pass.
- [ ] **Step 5:** Commit: `feat: hooks, init, doctor, skill and plugin manifests`.

**Checkpoint (real run, needs the owner's go-ahead because it installs a plugin):** in a scratch profile (`CLAUDE_CONFIG_DIR` and `LOG_FIRST_MEMORY_HOME` pointed at temp dirs, the synthetic corpus copied in), run `claude --plugin-dir <repo>`; confirm the pinned block appears at start, ask a question whose answer is only in the synthetic log and confirm the agent finds it with `recall`, exit, and confirm the new session was ingested. Then run `recall dream --force` once and confirm a summary row appears and no dreamer transcript was ingested. Record what happened in `docs/how-it-works.md`.

---

### Task 10: README, how-it-works, release check

**Files:**
- Create: `README.md`, `docs/how-it-works.md`, `tests/test_repo_hygiene.py`

**Interfaces:** none.

README sections, in order: one-sentence pitch; the three-tier diagram (text version from the spec); install (`/plugin marketplace add leandro-sartini/log-first-memory`, `/plugin install log-first-memory@log-first-memory`, `recall init`); what happens next (five short lines: ingest, search, pin, propose, measure); the commands; how rules are learned and why they need approval; privacy (the database is a local copy of your transcripts, including anything a tool printed; mode 600; nothing leaves the machine except the dreamer's model calls through your own Claude Code login; how to disable the dreamer; how to delete everything); configuration table with the defaults; credit to the essay with its URL, stating which parts come from it (raw log, SQL and full-text retrieval, the three-tier proposal) and which are this project's additions (use-sized cache, rule proposals, supersession marks), and that the additions have not been benchmarked; limitations (Claude Code only, undocumented transcript format, `read` is a coarse use signal); MIT.

- [ ] **Step 1: Write failing test** `test_repo_hygiene.py`: walk every tracked file (`git ls-files`) and fail if any contains a home-directory path of the form `/Users/<name>/` or `/home/<name>/` other than the placeholder `ana`, an email address other than `noreply@` forms, or any term listed in the environment variable `LOG_FIRST_MEMORY_FORBIDDEN` (comma-separated, case-insensitive; the owner sets it locally). The private terms themselves must never be written into a tracked file, since that would publish them; when the variable is unset the test prints a skip notice for that one check. Also assert no file under `fixtures/` or `tests/` exceeds 200 KB and that no `*.jsonl`, `*.db` or `*.gz` file is tracked.
- [ ] **Step 2:** Run; fix anything it finds.
- [ ] **Step 3:** Write `README.md` and `docs/how-it-works.md` (the life of a question, the life of a cached fact, the rule loop, the stats and how to read them, the checkpoint results from Task 9).
- [ ] **Step 4:** Run the whole suite, then `python3 -m compileall -q src` and `bin/recall doctor` against a fresh temp home. Expected: all pass, doctor healthy.
- [ ] **Step 5:** Commit: `docs: README and how-it-works`. Stop here and report to the owner. Creating the GitHub repo and pushing is their call.
