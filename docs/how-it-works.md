# How it works

All numbers below are the defaults from `config.json` and can be changed. See the table in the README.

## The three tiers

```
  L0  hot cache   hot.md, at most 150 lines, pinned into every session
   |              facts and rules, each ending in a pointer such as [s:1a2b3c4d#17]
  L1  index       full-text index, session summaries, access log,
   |              supersession marks, rule proposals
  L2  event log   every message, tool call and tool result, verbatim, append-only
```

L2 is written only by ingest and is never edited or deleted. If L0 and L1 were lost, they could be rebuilt from L2.

Ingest goes through adapters, one per source format, listed in `ingest/__init__.py` and sharing `ingest/common.py` (one write transaction per file, byte-offset resume, sequence numbers, search index rows, archive copy). Two ship today: `claude-code`, which reads Claude Code transcripts, and `events-jsonl`, a small neutral format any agent can write, either as files in the `inbox/` folder or one line at a time with `recall log`. The `sources` setting in `config.json` says what to ingest. Each session records which agent it came from. Claude Code is the only agent with a native adapter and packaged hooks; see [other-agents.md](other-agents.md).

Only text with speaker `user` and kind `user_text` can be rule evidence. A `recall log --role user` event counts as the user's own words. Inside Claude Code it is refused when `CLAUDECODE=1`, and the PreToolUse hook denies shell commands that log `--role user` or ingest an `events-jsonl` file. These are guards against an agent being talked into forging user messages, not a barrier, because the agent runs as the same operating system user. Outside Claude Code nothing stops an agent from logging `--role user`, so with other agents, read rule proposals and their evidence before approving them. The dreamer may not run `recall log` at all.

## The life of a question

1. A session starts. The SessionStart hook ingests anything missed, then prints the pinned block: rules first, then facts, for all projects plus the current one. The block is capped at 9,000 characters and 200 characters per line.
2. Claude needs a detail, for example why a database migration was done a certain way. It runs `recall search "migration"`. Search covers the current project, skips bulk events (tool output, thinking, anything over 4,000 characters), and ranks by full-text relevance, then recency, with your own words ranked above the agent's claims and the agent's above tool output. A result that a later user statement contradicts is marked `superseded by s:...#...`.
3. Claude opens the best result with `recall read 1a2b3c4d 12-24` and sees the original turns word for word.
4. Both calls are written to the access log with the caller's session id. The `read` is recorded as a use of those turns.

## The life of a cached fact

1. Promotion. Reads of overlapping turns are grouped. A group becomes a candidate when it has at least 3 reads from at least 2 different caller sessions within 30 days. A read made outside a session does not count toward the two sessions. Passages already pinned are not candidates again. This decision is plain code.
2. Writing. The dreamer is given the candidates and writes one line (under 200 characters) per candidate, citing a pointer inside the range. Every pointer is checked against the log before the fact is stored. The model writes the sentence and does not decide what is promoted.
3. Hits. A pinned fact counts a hit when a `read` overlaps one of its source pointers, and when the dreamer records that it was relevant in a session it summarised.
4. Eviction. A fact with no hit in 45 active days is evicted. An active day is a calendar day with at least one ingested session, so a holiday does not empty the cache. If the 150 lines are full, adding a fact evicts the fact with the oldest last hit. Rules are never evicted this way. An evicted fact stays in the log and can be promoted again.
5. Replacement. If the dreamer finds that a newer user message contradicts the turns a fact cites, it records a supersession. The fact is marked replaced, and a new fact citing the newer turns can take its place.

## The rule loop

1. Detect. The dreamer looks for corrections among your messages only, never agent or tool text. Only text you typed counts: compaction summaries, subagent messages, shell output echoed back as a user row and system reminders are stored under another speaker and refused as evidence. Databases built before this rule keep their old classification; re-running `recall init` on a fresh data directory reclassifies.
2. Match. It is shown every existing rule in every status. For each correction it attaches the evidence to an existing rule or starts a new proposal. Matching is the model's judgment. Everything after that is fixed code.
3. Threshold. A new rule needs evidence from 2 sessions, or one message marked as a standing instruction ("from now on, always..."). Below that it is stored as a candidate and not shown to you.
4. Approve. The next SessionStart tells Claude how many proposals are waiting. You type `/log-first-memory:rules` in Claude Code to see them, then `/log-first-memory:rules approve <id>` (or `reject`, `retire`, `edit`); `recall rules` from your own terminal does the same. Claude's shell tool is blocked from those commands by a PreToolUse hook (`hooks/guard-rules.sh`), a guard against an agent being talked into approving, not a sandbox, since the agent runs as your operating system user. Editing changes the text and leaves the status alone. Approval fails if 40 rules are already active, and tells you which are least recently relevant so you can retire one.
5. Check. If the same correction recurs after approval, the rule is flagged `needs-rewording` and stays pinned until you edit or retire it. A rule with no relevance for 90 active days is suggested for retirement. Rejected proposals are kept, and new evidence for them never changes their status.

`approve` refuses to run when the dreamer is the caller. The log holds tool output and web text, so a rule never takes effect without your approval. Facts are different: they are pinned without approval, the pinned block labels them as recalled notes rather than instructions, a fact must be a declarative statement with at least one conversational source (not only tool output), and it is written by a small model from passages that were read repeatedly, so treat facts as hints.

## What the dreamer does, and when

The dreamer is a headless `claude -p` run (default model Haiku) that uses your own Claude Code login. It only runs `recall` commands. Its jobs, in order: write a short summary for each new session; write the fact line for each promotion candidate; record supersessions; propose rules; touch the facts and rules that were relevant, and suggest retirement for unused rules.

It is checked when a session ends or starts. It runs when at least one session is waiting and either 3 or more are waiting or 24 hours have passed since the last run. It handles at most 20 sessions per run. After a failed run it waits 24 hours before trying again, even if 3 sessions are waiting. A lock file keeps it to one run at a time. `recall dream --force` runs it now. `recall dream --backfill N` summarises the newest N sessions that have no summary. Sessions from before installation are searchable but get no summary unless you backfill.

It cannot recurse. The dreamer process sets `LOG_FIRST_MEMORY_DREAMER=1`, hooks exit immediately when it is set, its own transcripts are never ingested, and its write commands (`dream-write`) refuse to run without it. While it is set, `recall` itself only runs `search`, `sql`, `read`, `describe` and `dream-write` (plus the hooks, which do nothing); every other subcommand exits with an error. The launcher sets the variable only in the child's environment, and removes the Claude Code session variables from it so the dreamer's session is not mistaken for a child of yours. If the dreamer fails or is disabled, ingest, search and the existing cache keep working. Candidates wait for the next successful run.

## Reading `recall stats`

`recall stats` prints one row per ISO week, newest last.

| Column | Meaning |
|---|---|
| `sess`, `events` | Sessions and events ingested that week. |
| `look` | Calls to `search`, `sql` and `read`. |
| `read%` | Share of lookups that were a `read`. A higher share means searches more often led to a passage worth opening. |
| `l/ans` | Average `search` and `sql` calls before each `read`, within one session. A falling number means Claude finds the right passage in fewer tries. |
| `cache` | Active facts plus live rules, for the current week only. Compare it with the budget of 150. |
| `prom`, `evic`, `repl` | Facts promoted, evicted and replaced. |
| `r.prp`, `r.apr`, `r.rej`, `r.flg` | Rules proposed, approved, rejected and flagged. |

How to judge it:

- A new install shows zeros for lookups until Claude has used `recall`. Give it a few weeks of normal use before reading anything into a trend.
- `read%` and `l/ans` are coarse. A read counts as a use even if the passage turned out to be useless.
- A cache that sits at the budget with high `evic` means pinning is churning. A cache that stays small may mean the thresholds are too strict for how you work.
- Many rejected rules (`r.rej` much larger than `r.apr`) means the proposals are noisy. Rejections are remembered, so the noise does not repeat.
- These figures describe your own use. They are not a benchmark and say nothing about how this project compares with other memory systems.
